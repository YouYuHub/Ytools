from util.media_limits import limit_media_messages, get_media_limits
# 标准库导入
# import re
from chat.protocols import normalize_api_type
from chat.protocols import native_store
import asyncio
from pathlib import Path
import copy
import json
import time
import threading
import uuid
from collections import deque
from contextlib import asynccontextmanager
# import inspect
from typing import Any, List, AsyncGenerator

# 自定义模块导入
from env_manager import (
    ChatModelConfigurationError,
    load_var,
    require_default_chat_config,
    set_ambient_model_selection,
)
from chat.chat_llm import ChatLLM
from config import (
    ChatLLMRequest,
    DEFAULT_REASONING_RETURN_MAX_LENGTH,
    DEFAULT_SUB_AGENT_ENABLED,
    DEFAULT_TOOL_CALL_STREAM_TIMEOUT_SECONDS,
    get_current_dir,
)
from memory.chat_memory import (
    get_chat_memory_manager,
    cleanup_chat_memory_manager,
    normalize_session_id,
)
from memory.file_memory import (
    cleanup_file_memory_manager,
    get_file_memory_manager,
    native_doc_batch_limit_error,
    resolve_message_media_refs,
    retire_native_document_parts,
)
from memory.chat_history_format import content_part_to_text
from memory.chat_history_format import resolve_recent_questions_token_budget
from memory.quote_format import (
    content_with_quotes,
    normalize_quotes,
)
from memory import file_history as _file_history
from memory.generation_scope import isolate_generation_memory
from factory.agent_runtime import tool_registry
from factory.agent_runtime.todo_runtime import TodoLoopGuard, TodoContext, latest_todo_exchanges
from factory.agent_runtime.tool_control import run_sync_tool
from factory.agent_runtime.builtin_tools import (
    ASK_ANSWER_PREFIX,
    ASK_USER_TOOL_NAME,
    EDIT_FILE_NAME,
    APPLY_PATCH_NAME,
    READ_FILE_NAME,
    RUN_COMMAND_NAME,
    COMMAND_TOOL_NAMES,
    SEARCH_FILES_NAME,
    SUB_AGENT_TOOL_NAME,
    SUB_AGENT_LIST_TOOL_NAME,
    TODO_TOOL_NAME,
    WRITE_FILE_NAME,
    READ_MEDIA_NAME,
    READ_DOCUMENT_NAME,
    collect_injected_media_keys,
    collect_media_references,
    inject_builtin_tools,
    is_builtin_tool,
    model_tool_output_char_budget,
    document_output_token_budget,
    resolve_default_command_shell,
    normalize_ask_questions,
    normalize_sub_agent_task,
    normalize_todo_items,
    execute_read_media,
    execute_read_document,
    load_any_media_model_part,
    assemble_injected_media_parts,
    retire_prior_video_parts,
    try_execute_builtin_command_tool,
    try_execute_builtin_file_tool,
)
from factory.agent_runtime.chat_runtime import (
    parse_bool_like,
    parse_return_length,
    frontend_provides_full_history,
    build_request_messages,
    # log_upstream_assistant_messages,  # noqa: F401 — 临时核对 API 消息时启用
    estimate_message_tokens,
    estimate_messages_tokens,
    estimate_request_context_tokens,
    estimate_send_context_tokens,
    estimate_text_tokens,
    estimate_tool_definition_tokens,
    resolve_model_max_input_tokens,
    UsageAccumulator,
    # V1 sub_agent：以下原私有实现迁入 chat_runtime，父/子循环共用
    parse_sse_event as _parse_sse_event,  # noqa: F401
    filter_tool_calls_fields as _filter_tool_calls_fields,  # noqa: F401
    merge_function_call_delta as _merge_function_call_delta,  # noqa: F401
    merge_tool_call_delta as _merge_tool_call_delta,  # noqa: F401
    reasoning_content_for_tool_call as _reasoning_content_for_tool_call,  # noqa: F401
    copy_for_request,
)
from factory.agent_runtime.context_compaction import (
    ContextCompactionError,
    _find_current_round_start,
    _has_tool_trace,
    build_oversized_tool_feedback,
    compact_active_round_context_if_needed,
    compact_session_history_if_needed,
    load_context_compaction_settings,
    make_oversized_result_preview,
    resolve_effective_summary_budget,
    resolve_history_target_tokens,
    resolve_oversized_result_token_threshold,
    resolve_context_compaction_threshold,
)
from factory.agent_runtime.round_lease import RoundAbandoned, lease_path_for, new_lease, revoke_lease_file  # noqa: E402
from factory.agent_runtime.tool_executor import (
    execute_tool_round,
    normalize_tool_calls,
    prepare_tool_execution,
)
from factory.agent_runtime.text_tool_call import TextToolCallBuffer, text_tool_call_reminder
from factory.agent_runtime.sub_agent import (
    SubAgentContext,
    load_sub_agent_limits,
    new_agent_id,
    run_sub_agent_batch,
)
from factory.session_worker import (
    get_worker_proxy,
    peek_worker_proxy,
    sweep_dead_worker_proxies,
)

from util.logger import debug_stream_print, get_logger

logger = get_logger("factory.chat_factory")




# 记录当前后台运行的会话生成任务（session_id -> _SessionStream）
# 前端刷新/断开 SSE 连接时，后台任务不会被取消，事件持续写入缓冲与 JSONL
_SESSION_STREAMS: dict[str, "_SessionStream"] = {}
_SESSION_STREAM_MAX_BUFFER = 20000  # 有界环形缓冲：防止长时间无消费时内存膨胀


# ---- 思考回传 / 工具流超时的配置读取（保留在本命名空间） ----
# 这些 loader 曾随共享纯函数一起迁入 agent_runtime.chat_runtime，但父循环
# 走 chat_factory.load_var 的路径（测试/运行时可直接 patch 本命名空间），
# 因此这里保留本地实现；chat_runtime 侧同签名函数供子任务等独立调用方使用。
# 请求副本的思考回传整形显式传入 limit，保证 cf.* 打桩对下游行为生效。
def _load_reasoning_return_max_length(default: int = DEFAULT_REASONING_RETURN_MAX_LENGTH) -> int:
    return parse_return_length(
        load_var("REASONING_RETURN_MAX_LENGTH", default), default
    )


def _load_tool_call_stream_timeout(
    default: float = DEFAULT_TOOL_CALL_STREAM_TIMEOUT_SECONDS,
) -> float:
    """工具调用流式阶段（SSE 输出 tool_calls 期间）无输出超时秒数（0=不限制）。"""
    raw = load_var("TOOL_CALL_STREAM_TIMEOUT_SECONDS", default)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return float(default)
    return value if value > 0 else 0.0


def _copy_for_request(messages: List[dict], api_type=None) -> List[dict]:
    return copy_for_request(messages, limit=_load_reasoning_return_max_length(), api_type=api_type)


def _format_tool_result(result: Any) -> str:
    if isinstance(result, dict):
        # 内置文件工具的展示用 diff 与版本链入链数据：只推送前端与落盘，不进入模型上下文
        model_result = result.get("_model_result")
        result = model_result if isinstance(model_result, dict) else {
            k: v for k, v in result.items()
            if k not in ("_file_diff", "_file_history", "_model_result", "_file_history_resync")
        }
        # 原生文档块（read_document 返回）：数据本体为 base64，绝不能进入
        # 模型文本上下文或 JSONL；只保留可追溯文件引用和一次性发送说明
        native_block = result.pop("native", None)
        if isinstance(native_block, dict):
            native_document = {
                "filename": str(native_block.get("source_filename") or native_block.get("filename") or ""),
                "file_ref": str(
                    result.get("file_ref")
                    or native_block.get("file_ref")
                    or native_block.get("stored_name")
                    or ""
                ),
                "delivery": "下一次模型请求发送一次；之后需要原文时重新调用 read_document",
            }
            for key in ("page_start", "page_end", "total_pages"):
                if native_block.get(key) is not None:
                    native_document[key] = native_block[key]
            result["native_document"] = native_document
    if isinstance(result, str):
        return result
    try:
        return json.dumps(result, ensure_ascii=False)
    except Exception:
        return str(result)


async def _record_file_history(
    session_id: str,
    tool_name: str,
    raw_result: Any,
    round_number: int,
) -> None:
    """Record before formatting/caching so UI, model and replay see the same status."""
    from factory.agent_runtime.file_history_result import record_result
    await asyncio.to_thread(record_result, raw_result, session_id, tool_name, round_number)


def _merge_usage_values(total: dict[str, Any], delta: dict[str, Any]) -> None:
    if not isinstance(delta, dict):
        return
    for key, value in delta.items():
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            existed = total.get(key, 0)
            if not isinstance(existed, (int, float)) or isinstance(existed, bool):
                existed = 0
            total[key] = existed + value
        elif isinstance(value, dict):
            child = total.get(key)
            if not isinstance(child, dict):
                child = {}
                total[key] = child
            _merge_usage_values(child, value)


# 思考过程（reasoning_content）回传长度：0=不回传，负数=全部回传，正数=保留末尾 N 字符
_DEBUG_REASONING_PREVIEW_CHARS = 100


def _messages_debug_summary(messages: List[dict[str, Any]]) -> str:
    """打印消息概要，并单独显示每条消息最多 100 字符的思考摘要。"""

    def sanitize(value: Any, key: str = "") -> Any:
        if isinstance(value, dict):
            return {item_key: sanitize(item, str(item_key)) for item_key, item in value.items()}
        if isinstance(value, list):
            return [sanitize(item, key) for item in value]
        if isinstance(value, str):
            if key == "url" and value.startswith("data:"):
                return value.split(",", 1)[0] + ",<base64省略>"
            if key in ("data", "file_data"):
                return "<base64省略>"
        return value

    if not isinstance(messages, (list, tuple)):
        return "[]"
    lines: list[str] = []
    for index, msg in enumerate(messages):
        reasoning = msg.get("reasoning_content") if isinstance(msg, dict) else None
        summary_msg = dict(msg) if isinstance(msg, dict) else msg
        if isinstance(summary_msg, dict):
            summary_msg.pop("reasoning_content", None)
        line = f"[{index}]{sanitize(summary_msg)!s}"
        if len(line) > 100:
            line = line[:99] + "…"
        if isinstance(reasoning, str) and reasoning:
            preview = reasoning[:_DEBUG_REASONING_PREVIEW_CHARS]
            if len(reasoning) > _DEBUG_REASONING_PREVIEW_CHARS:
                preview += "…"
            line += f" reasoning_content[{len(reasoning)}]={preview!r}"
        lines.append(line)
    if not lines:
        return "[]"
    return "[\n\t" + ";\n\t".join(lines) + "\n]"


# 当前工作路径为<{_format_tool_result(get_current_dir())}>
# 本轮工具集合由用户选择并由系统注入，你只能调用当前可见工具（如果用户提供了）；禁止臆造、改名或扩展工具。
# 如果任务已完成，直接给最终答复。
# 系统提示词构建已模块化到 factory/system_prompt.py（工作路径 + 环境说明 +
# 工具规则 + 回传长度/工具超时等可变配置说明）。此处 re-export 保持既有
# 导入路径（routers/chat_router 等）不变；build_runtime_system_text 每次构造
# 都实时读取 load_var，用户改配置后下一轮对话即生效。
from factory.system_prompt import build_runtime_system_text  # noqa: F401


async def load_all_tools() -> None:
    """加载并过滤工具，同时构建 MCP 映射。"""
    # 发送路径复用工具探测缓存：缓存新鲜时不再逐服务拉起 MCP 子进程重探
    # （子进程冷启动可能耗时数秒，逐消息探测会拖慢每条消息的首字节），
    # 过期才重探；servers 配置变更时热重载线程会强制刷新缓存
    ttl = tool_registry.tools_cache_ttl_seconds()
    if ttl > 0 and tool_registry.get_cached_tools_payload(ttl) is not None:
        return
    await tool_registry.refresh_tools_from_mcp(get_current_dir())
    logger.info(f"✅ 已加载 {len(tool_registry.ALL_TOOLS)} 个工具，构建 {len(tool_registry.TOOL_MCP_SERVERS)} 个MCP映射")
logger.info("工具将按需实时刷新（来源: setting/mcp_servers.json）")


# _parse_sse_event / _filter_tool_calls_fields / _merge_function_call_delta /
# _merge_tool_call_delta 已迁入 factory/agent_runtime/chat_runtime.py，
# 由上方 import 别名 re-export（父/子 Agent 循环共用，见 docs/sub_agent_v1.md §6.2）


def _sse_error_payload(message: str) -> str:
    return f"data: {json.dumps({'error': message}, ensure_ascii=False)}\n\n"


def _normalize_question_parts(content) -> list | None:
    """克隆当前轮提问的 content 部件供回放补气泡（深拷贝防后续就地改写）。

    统一归一为「部件列表」：纯文本 content 包装成单个 text 部件——前端回放
    补建提问气泡时 content 形态一致（编辑回填/媒体芯片解析共用同一数据源），
    文本提问也能拿到完整 content。多模态时部件内 media:// 引用串很小，可直接
    深拷贝持有——必须在 resolve_message_media_refs 把原消息就改为 base64
    之前调用，否则副本会被巨型 data URL 污染。
    """
    if isinstance(content, str):
        text = content.strip()
        return [{"type": "text", "text": content}] if text else None
    if not isinstance(content, list) or not content:
        return None
    try:
        import copy as _copy

        return _copy.deepcopy(content)
    except Exception:
        return None


def _tool_name_from_definition(tool_def: dict) -> str:
    if not isinstance(tool_def, dict):
        return ""
    func_info = tool_def.get("function")
    if not isinstance(func_info, dict):
        return ""
    name = func_info.get("name")
    return name if isinstance(name, str) else ""



class _SessionStream:
    """一次后台 Agent 生成任务的环形事件缓冲 + 订阅管理。

    - 生成循环独立任务运行：页面刷新不再中止生成；
    - 后到的消费者从任务回放日志恢复全部事件；有界 deque 只作为热缓存，
      不能用它的容量限制长任务的可恢复范围；
    - 消费端断线不影响生产端；完整日志随任务订阅结束释放。
    """

    def __init__(self, session_id: str):
        self.session_id = session_id
        self.task: asyncio.Task | None = None
        self.buffer = deque(maxlen=_SESSION_STREAM_MAX_BUFFER)
        from .agent_runtime.stream_replay import StreamReplayJournal
        self._replay_journal = StreamReplayJournal()
        self._buffer_end_offsets = deque(maxlen=_SESSION_STREAM_MAX_BUFFER)
        self._replay_lock = threading.Lock()
        self._replay_complete = True
        self._replay_has_history_prefix = False
        self._round_start_offset = 0
        self._replay_readers = 0
        self.seq = 0              # 已放入缓冲的事件总条数
        self.round_start_seq = 0  # 任务回放起点（首个循环检查点记录，此后不变）
        self._round_start_set = False
        self.done = False
        self.question_text = ""   # 本轮初始用户提问（回放时补前端气泡用）
        self.question_parts: list | None = None  # 提问原始 content 部件（含 media:// 引用，前端重建气泡用）
        self.question_quotes: list | None = None  # 本轮引用快照（回放 marker 携带，前端重建引用卡片用）
        self.live_round_no: int | None = None  # 本轮最终轮次号（round_started 推送时记录，回放 marker 携带）
        # 原地重发目标轮次（任务接受时由请求 target_round 记录）：附接 marker 携带
        # replaces_round，前端据此撤掉被替换旧轮（不校验文本——编辑改了文本是常态）。
        # 每任务新建 stream 对象，无跨任务污染；普通/插入/续跑任务保持 None。
        self.target_round: int | None = None
        # 本轮开始墙钟（epoch ms）：注册时先记任务接受时刻（近似），检查点确认/
        # worker 事件到达后覆盖为精确值。附接 marker 独立携带它（不随轮次号门控），
        # 否则确认前的附接拿不到起点，前端计时从附接时刻重计。
        self.live_round_started_at_ms: int | None = int(time.time() * 1000)
        self.live_round_model: dict | None = None  # 本轮生效聊天模型（round_model 推送时记录，回放 marker 携带）
        self.live_round_usage_total: dict | None = None  # 本轮绝对累计用量（缓冲截断后附接仍可恢复）
        self.user_stop_requested = False  # 手动停止触发的取消（区别于新消息打断/服务关停）
        self.stop_requested = False  # 仅属于这个生成任务，不存放在历史管理器中
        # 写令牌（round lease）：本轮历史写权限。用户停止时主进程 revoke 后，
        # 本轮的遗留写入（迟到工具返回/子 agent 上报）会被丢弃，因此停止接口
        # 无需阻塞等它们退出（P0 软停止）。epoch 随 round_started 下发。
        self.round_lease: Any = None
        self.cond = asyncio.Condition()
        # 运行中注入的用户消息队列（消息引导，inline 模式）：inject 接口写入，
        # 生成循环每轮检查点经 pop_injected_message 取出；与 worker 模式的
        # _WorkerStreamAdapter.pop_injected_message 保持鸭子类型一致
        self.injected_messages: deque = deque(maxlen=16)

    def pop_injected_message(self) -> dict | None:
        """非阻塞取一条运行中注入的用户消息；队列为空返回 None。"""
        if self.injected_messages:
            return self.injected_messages.popleft()
        return None

    def emit(self, chunk: str) -> None:
        if not isinstance(chunk, str):
            return
        with self._replay_lock:
            end = None
            if self._replay_complete:
                try:
                    end = self._replay_journal.append(chunk)
                except (OSError, ValueError) as error:
                    # Replay storage failure must not stop the real task.
                    self._replay_complete = False
                    logger.warning(f"任务完整回放日志不可用，保留历史快照与热缓存：{error}")
                    self._replay_journal.close()
            self.buffer.append(chunk)
            self._buffer_end_offsets.append(end)
            self.seq += 1

    def acquire_replay(self):
        with self._replay_lock:
            self._replay_readers += 1
            return (self.round_start_seq, self._round_start_offset,
                    self._replay_complete and not self._replay_has_history_prefix)

    def release_replay(self):
        with self._replay_lock:
            self._replay_readers -= 1
            if self.done and self._replay_readers == 0:
                self._replay_journal.close()

    def read_replay(self, seen, offset):
        with self._replay_lock:
            base = self.seq - len(self.buffer)
            if seen < base and self._replay_complete:
                try:
                    chunk, offset = self._replay_journal.read(offset)
                    return chunk, seen + 1, offset, False
                except (OSError, ValueError) as error:
                    self._replay_complete = False
                    logger.warning(f"任务回放日志读取失败，退回热缓存：{error}")
                    self._replay_journal.close()
            gap = seen < base
            seen = max(seen, base)
            index = seen - base
            return self.buffer[index], seen + 1, self._buffer_end_offsets[index], gap

    def notify(self) -> None:
        async def notify_all() -> None:
            async with self.cond:
                self.cond.notify_all()
        try:
            asyncio.get_running_loop().create_task(notify_all())
        except RuntimeError:
            pass

    def notify_threadsafe(self, loop: asyncio.AbstractEventLoop | None) -> None:
        """供 worker 事件 reader 线程调用：把唤醒调度回主事件循环。"""
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self.notify)
        except RuntimeError:
            pass

    def set_round_start(self) -> None:
        # 提问落盘后及每轮循环开始处调用，但只有首次生效（任务起点）。运行中任务
        # 的 chat_round 尚未落盘（任务收尾才写 JSONL），刷新重连必须回放
        # 整个任务的事件才能重建此前轮次的界面；若每轮都重置起点，前端
        # 只能收到当前轮的实时数据，任务早期步骤会全部丢失
        with self._replay_lock:
            if not self._round_start_set:
                self.round_start_seq = self.seq
                self._round_start_offset = self._replay_journal.end
                self._round_start_set = True

    async def finish(self) -> None:
        with self._replay_lock:
            self.done = True
            if self._replay_readers == 0:
                self._replay_journal.close()
        async with self.cond:
            self.cond.notify_all()

    def is_running(self) -> bool:
        return self.task is not None and not self.task.done() and not self.done


def _get_session_stream(session_id: str) -> _SessionStream | None:
    return _SESSION_STREAMS.get(session_id)


def _set_session_stream(session_id: str) -> _SessionStream:
    if len(_SESSION_STREAMS) > 128:
        for done_sid, done_stream in list(_SESSION_STREAMS.items()):
            if done_stream.done and (done_stream.task is None or done_stream.task.done()):
                _SESSION_STREAMS.pop(done_sid, None)
    stream = _SessionStream(session_id)
    _SESSION_STREAMS[session_id] = stream
    return stream


async def _stream_emit(stream: _SessionStream, chunk: str) -> None:
    stream.emit(chunk)
    stream.notify()


async def _emit_compaction_event(
    stream: _SessionStream,
    session_chat_memory: Any,
    payload: dict[str, Any],
) -> None:
    """压缩进度事件：先推送 SSE 帧，再按同一份 payload 持久化。

    顺序刻意如此：实时显示优先，落盘不得阻塞推送（Windows 上文件可能被
    搜索索引/杀软短暂占用，落盘重试会拖慢 SSE）；落盘失败只影响历史
    加载，不阻断实时展示，打 WARN 即可。两处字段结构完全一致。

    例外：phase="delta" 是压缩模型的思考/正文增量帧，只用于实时渲染，
    体量大且无回放价值，不落盘（历史回放使用 done 事件的 summary_text）。
    round scope 事件归入当前 chat_round.events，session scope 仍为独立 JSONL 行。
    """
    await _stream_emit(stream, f"data: {json.dumps(payload, ensure_ascii=False)}\n\n")
    if payload.get("phase") == "delta" or payload.get("event") == "responses_compaction" or "warning" in payload:
        return
    try:
        add_event = getattr(session_chat_memory, "add_context_compaction_event", None)
        if callable(add_event):
            await add_event(payload)
    except Exception as exc:
        logger.warning(f"压缩事件落盘失败：{exc}")


async def _apply_session_todo(session_chat_memory, tool_args: Any) -> tuple[dict[str, Any], list[dict[str, str]] | None]:
    """校验并落盘模型提交的任务计划；返回 (工具结果, 规整后的列表或 None)。

    校验不依赖模型自觉：id 缺失/重复、多个 in_progress 等模型常见违约由
    normalize_todo_items 自动修复并随结果告警（提示下次保持稳定 id）；
    上一版计划直接读会话 _meta.todo（不信任模型自报的旧状态），保证全量
    更新时未携带 id 的同内容步骤继承原 id；硬性错误（content 空/超长、
    status 非法、超 20 项）返回带条目序号的纠错原因，帮助模型一次修正。
    """
    raw_todos = tool_args.get("todos") if isinstance(tool_args, dict) else None
    try:
        prev_items = await session_chat_memory.get_session_todo()
    except Exception:
        prev_items = []
    items, notices, error_reason = normalize_todo_items(
        raw_todos, prev_items=prev_items)
    if items is None:
        return {"success": False, "error": error_reason or "todos 参数无效"}, None
    # 模型偶尔在全部完成后再次提交同一计划，甚至把每项 id 全部换掉。
    # 内容和状态未变时保留原计划及稳定 id，避免重复写盘与无意义的状态变化。
    if prev_items and len(items) == len(prev_items) and all(
        item["content"] == prev.get("content")
        and item["status"] == prev.get("status")
        for item, prev in zip(items, prev_items)
    ):
        complete = all(item["status"] == "done" for item in prev_items)
        return {
            "success": True,
            "message": (
                "任务计划已全部完成且没有变化，请直接汇总结果答复用户，"
                "无需再次调用 todo_write"
                if complete else "任务计划没有变化，无需重复提交"
            ),
            "plan_complete": complete,
            "unchanged": True,
            "todos": prev_items,
        }, prev_items
    await session_chat_memory.update_session_todo(items)
    done_count = sum(1 for item in items if item["status"] == "done")
    in_progress_count = sum(1 for item in items if item["status"] == "in_progress")
    pending_count = len(items) - done_count - in_progress_count
    plan_complete = bool(items) and done_count == len(items)
    # 首次创建 vs 后续更新：给模型不同的语境反馈
    is_new_plan = not prev_items
    if not items:
        message = "任务计划已清空；请继续实际任务，简单任务无需重新建立计划。"
    elif plan_complete:
        message = (
            f"任务规划全部完成（{done_count}/{len(items)} 项）："
            "请汇总执行结果直接答复用户；如无新的计划，无需再调用本工具"
        )
    elif is_new_plan:
        message = (
            f"任务计划已创建（共 {len(items)} 项，进行中 {in_progress_count} 项，"
            f"待办 {pending_count} 项）：开始执行某步骤前将其设为 in_progress"
        )
    else:
        message = (
            f"任务计划已更新（共 {len(items)} 项，已完成 {done_count} 项，"
            f"进行中 {in_progress_count} 项，待办 {pending_count} 项）"
        )
    result: dict[str, Any] = {
        "success": True,
        "message": message,
        # 机器可读完成标记：模型无需解析 message 即可判断计划是否收官
        "plan_complete": plan_complete,
        # 回写规整后的完整列表：模型据此对齐自动分配/继承出的最终 id，
        # 避免长对话中工具结果被截断后丢失 id 记忆
        "todos": items,
    }
    if notices:
        result["warnings"] = notices
    return result, items


def _request_has_new_user_message(tool_request: ChatLLMRequest) -> bool:
    for msg in tool_request.messages or []:
        role = getattr(msg, "role", None)
        content = getattr(msg, "content", None)
        if role == "user" and content_part_to_text(content).strip():
            return True
    return False


# 任务内压缩使用的「完整请求目标」暂存槽：由 _compact_task_context_if_needed 写入，
# 紧接的单轮工具轨迹压缩读取，保证两部分共享同一预算（用户目标 = 历史部分预算，
# 需加上 system/tools/摘要预留/问题索引 才能与全量估算比较）。
# 0 表示本轮未启用用户目标（走动态可用空间）。
_last_task_compaction_target: int = 0


async def _compact_task_context_if_needed(
    messages: List[dict[str, Any]],
    tool_request: ChatLLMRequest,
    session_chat_memory: Any,
    stream: Any,
    *,
    threshold: int,
    backend_history_rounds: int,
    runtime_sys_text: str,
    file_block_text: str,
    event_emitter: Any,
) -> List[dict[str, Any]] | None:
    """任务内上下文预算管理：达到阈值时压缩历史并重建内存消息。

    触发：全量上下文估算 > threshold（单轮阈值 = min(聊天,压缩)窗口 × 比例）。
    行为：
    1. 按当前完整窗口目标与不可压缩内容动态计算历史预算，压缩超预算的已完成轮次；
    2. 从持久层重建历史消息，主 system 保持在首位，累计摘要与最近问题排在其后；
    3. 暂时原样保留当前任务轮，随后由单轮压缩将工具轨迹纳入同一个完整窗口目标。

    返回重建后的 messages；未触发返回 None。

    另有一个模块级槽 `_last_task_compaction_target`：任务内压缩若使用了用户目标，
    就把「历史目标 + 不可压缩固定开销」换算出的完整请求目标暂存于此，供紧接的
    单轮工具轨迹压缩共用同一预算（两项变量不跨函数可见，用返回值会破坏既有
    `messages | None` 契约）。
    """
    global _last_task_compaction_target
    _last_task_compaction_target = 0
    # 发送口径：历史思考不随请求回传（copy_for_request 剥离），估算需一致，
    # 否则长任务的大量思考会把全量估算推高到远低于真实规模的阈值时误触发
    context_now = estimate_send_context_tokens(messages, tool_request.tools)
    if threshold <= 0 or context_now <= threshold:
        return None
    if getattr(tool_request, "wire_protocol", None) == "responses":
        # Include newly completed tool/media results in the frozen native window.
        # The previous model request predates these results.
        tool_request.messages = build_request_messages(copy_for_request(messages, api_type="responses"))
    round_start = _find_current_round_start(messages)
    active_messages = messages[round_start:] if round_start is not None else []
    system_message = messages[0] if messages and isinstance(messages[0], dict) and messages[0].get("role") == "system" else None
    # ===== 任务内动态历史预算 =====
    # 预算 = 阈值扣掉系统提示、工具定义、当前轮轨迹、摘要预留、问题索引与
    # 安全余量，剩下的就是本批可以"原样保留为原始对话"的历史额度；超出的
    # 部分才进摘要。这样超窗主因来自当前轮轨迹时（历史本身放得下），历史
    # 不会被无谓压缩。
    # 历史轮次窗口（原 keep_rounds）已废弃：不再有"保留最近 N 轮"的下限，
    # 保留量完全由预算决定。
    compaction_settings = load_context_compaction_settings()
    system_tokens = estimate_message_tokens(system_message) if system_message else 0
    tools_tokens = estimate_tool_definition_tokens(tool_request.tools)
    active_tokens = estimate_send_context_tokens(active_messages)
    summary_reserve = resolve_effective_summary_budget(compaction_settings)
    safety_reserve = max(1024, threshold // 32)
    # 问题索引预留随 RECENT_QUESTIONS_TOKEN_BUDGET 现读，与实际回传口径一致
    questions_reserve = resolve_recent_questions_token_budget()
    history_budget = max(
        2048,
        threshold - system_tokens - tools_tokens - active_tokens
        - summary_reserve - questions_reserve - safety_reserve,
    )
    # 任务进行中触发压缩时，用户设置的目标（target_tokens）语义为「历史部分预算」：
    # 它只管历史轮次的原始对话规模，不再背系统提示词 / 工具定义 / 当前轮用户
    # 消息 / 摘要预留这些不可压缩的固定开销。
    #
    # 旧实现把目标当「完整请求目标」去减固定开销：628k 窗口下 system+tools+当前轮
    # 往往就能吃掉一个小目标（如 60k），减法结果为负 → max(2048) 兜底成 2048，
    # 历史被压得几乎清零（实测会话事件里反复出现 limit=2048、after 只剩 1~2k），
    # 而用户设的 60k 完全没起作用。现在目标直接就是历史预算，只受「动态可用
    # 空间」上限约束，保证压缩后完整请求仍然不超窗。
    history_target = resolve_history_target_tokens(compaction_settings)
    target_history_budget = 0
    if history_target > 0:
        target_history_budget = history_target
        history_budget = min(history_budget, target_history_budget)
        # 换算成完整请求目标：单轮压缩要拿它与 before_tokens（全量估算）比。
        # 直接把用户目标（历史部分）当完整目标比，60000 永远小于 system+tools，
        # 会导致 target_reduction_needed 恒真、每轮多压一次。
        _last_task_compaction_target = (
            target_history_budget + system_tokens + tools_tokens
            + summary_reserve + questions_reserve
        )
    task_summary_budget = (
        resolve_effective_summary_budget(
            compaction_settings,
            target_tokens=history_budget,
        )
        if target_history_budget > 0 else None
    )
    logger.info(f"任务内上下文 {context_now} tokens 超过阈值 {threshold}，"
        f"动态历史预算 {history_budget}（系统 {system_tokens} + 工具 {tools_tokens} + "
        f"当前轮 {active_tokens} + 摘要预留 {summary_reserve} + 问题索引 "
        f"{questions_reserve} + 余量 {safety_reserve}；"
        f"用户历史目标 {history_target or '未启用'}，取较小值后实际预算 {target_history_budget or '未启用'}），"
        f"预算内轮次保留原始对话，超出部分压缩")
    await compact_session_history_if_needed(
        session_chat_memory,
        tool_request,
        settings=compaction_settings,
        budget_tokens=history_budget,
        summary_budget_tokens=task_summary_budget,
        enforce=True,
        # 不再 force_all：预算内的最近轮次保留为原始对话（保真），仅压缩超出
        # 预算的旧轮次；压缩量由实际可用空间（或历史压缩目标）决定。
        force_all=False,
        # 历史轮次窗口已废弃：尾部保留量由预算（目标 / 可用空间）决定，
        # 不按轮数截断（窗口外的轮次不再被丢弃，模型侧不会静默失忆）
        tail_rounds_limit=None,
        event_emitter=event_emitter,
        # 触发来源 = 任务内检查点：全量上下文（含当前轮轨迹）超阈值，
        # 强制压缩历史；trigger_context_tokens / trigger_threshold 传
        # 真实触发规模与阈值（全量 vs 363,800 式单轮阈值），与历史预算区分
        trigger_reason="task",
        trigger_context_tokens=context_now,
        trigger_threshold=threshold,
    )
    history_messages = await session_chat_memory.get_context_messages(
        # 0 = 不限制轮次（历史轮次窗口已废弃）
        max_rounds=0
    )
    # 主 system（persona+运行时文本+文件块）保持在首位，累计摘要/最近问题排在
    # 其后：不再把运行时文本混入【历史压缩摘要】消息，也不向已含文件块的
    # system_message 重复追加 file_block_text。
    if system_message is not None:
        rebuilt = [dict(system_message)]
    else:
        rebuilt = [{
            "role": "system",
            "content": (
                "你是一个聪明的助手，正在使用 Ytools 程序帮忙用户，你需要自行判断是否需要调用工具；工具结果直接返回给你，请结合结果继续任务，并根据用户使用的语言回答用户问题。\n"
                + runtime_sys_text
                + file_block_text
            ),
        }]
    rebuilt.extend(history_messages)
    rebuilt.extend(active_messages)
    after_tokens = estimate_send_context_tokens(rebuilt, tool_request.tools)
    logger.info(f"任务内历史重建完成：{context_now} -> {after_tokens} tokens")
    return rebuilt


async def _emit_sub_agent_event(session_chat_memory, stream, payload: dict[str, Any]) -> None:
    """sub_agent 事件统一出口：JSONL 落盘（timestamp 补齐 + 检查点快照）+ SSE 推送。

    JSONL 与 SSE 携带同构字段（SSE 另有 delta/heartbeat 推流事件，不落盘）。
    落盘失败不阻断推流；两次写入都在事件循环内串行完成（子任务事件只在
    事件循环同步守卫块内写历史，禁止工作线程写历史——_write_guard 跨进程
    文件锁不可重入）。
    """
    if payload.get("event") == "model_response" and payload.get("protocol") == "responses":
        await session_chat_memory.add_chat_history(payload)
        return
    if payload.get("phase") == "tool_result":
        pending = session_chat_memory._round_store.pending_round or {}
        if any(event.get("event") == "sub_agent" and event.get("phase") == "tool_result"
               and event.get("agent_id") == payload.get("agent_id")
               and event.get("tool_call_id") == payload.get("tool_call_id")
               for event in pending.get("events", [])):
            return
    if payload.get("phase") not in {"delta", "heartbeat"}:
        try:
            await session_chat_memory.add_sub_agent_event(payload)
        except Exception as persist_error:
            logger.warning(f"sub_agent 事件落盘失败（phase={payload.get('phase')}）: {persist_error}")
    try:
        await _stream_emit(
            stream,
            f"data: {json.dumps({'event': 'sub_agent', **{k: v for k, v in payload.items() if k != 'provider_state'}}, ensure_ascii=False)}\n\n",
        )
    except Exception as sse_error:
        logger.warning(f"sub_agent 事件推送失败（phase={payload.get('phase')}）: {sse_error}")


def _build_sub_agent_contexts(
    sub_agent_calls: list[tuple[int, dict, str, list[dict] | None, str | None, dict | None]],
    *,
    round_tools: list[dict[str, Any]],
    round_tool_servers: dict[str, str],
    session_id: str,
    session_chat_memory,
    stream,
    stop_checker,
    round_tool_original_names: dict[str, str] | None = None,
    parent_vision_enabled: bool | None = None,
    parent_round_number: int = 0,
    reply_token_budget: int = 0,
) -> list["SubAgentContext"]:
    """把父循环收集的 sub_agent 调用转成 SubAgentContext 列表（docs/sub_agent_v1.md §6.1）。

    工具快照在派发时刻固化：
    - 剔除 sub_agent（V1 禁止嵌套）、sub_agent_list（子不能查/接续兄弟）与
      ask_user（子任务无用户通道）；
    - read_media：父级本轮未启用，或模型不支持视觉（parent_vision_enabled
      为 False）时一律不注入——schema 不进子任务请求，子模型就无从知道并
      调用该工具（支持时正常注入，子任务执行链已接内置处理）。
    - 接续调用（元组带 resume_agent_id/resume_state）：沿用历史 agent_id，
      Runner 从 resume_state 恢复后把本次 task 追加续跑；新派发的 ID 生成
      会避开同批接续 ID，不会撞车。
    """
    limits = load_sub_agent_limits()
    used_agent_ids: set[str] = {call[4] for call in sub_agent_calls if call[4]}
    try:
        # 新派发同时避开已落盘 ID：否则撞车会静默覆盖另一个子智能体的
        # 可续跑状态（旧脚注随即指向错误的状态文件）。读盘失败不阻断派发。
        from memory.sub_agent_store import state_dir as _sub_agent_state_dir
        _state_dir = _sub_agent_state_dir(session_id)
        if _state_dir.is_dir():
            used_agent_ids.update(
                path.name[:-len(".json")] for path in _state_dir.glob("agent_*.json"))
    except (ValueError, OSError):
        pass
    contexts: list["SubAgentContext"] = []
    # 派发层 read_media 可见性按"实际执行子任务的模型"判定：
    # sub_agent_model 独立子模型支持视觉 → 注入；父级/子模型不支持视觉 → 不注入
    #（schema 不进子任务请求，子模型就无从知道并调用该工具）
    from factory.agent_runtime.sub_agent import resolve_sub_agent_vision_enabled
    sub_vision_enabled = resolve_sub_agent_vision_enabled(parent_vision_enabled)
    read_media_blocked = not sub_vision_enabled
    for agent_index, (tool_index, tc, task_text, initial_todo, resume_agent_id, resume_state) in enumerate(sub_agent_calls):
        tool_call_id = tc.get("id", "") if isinstance(tc, dict) else ""
        # 子工具白名单 = 父级本轮工具快照 − sub_agent − ask_user。
        child_tools: list[dict[str, Any]] = []
        child_servers: dict[str, str] = {}
        child_original_names: dict[str, str] = {}
        for tool_def in round_tools:
            tool_name = _tool_name_from_definition(tool_def)
            if not tool_name or tool_name in (SUB_AGENT_TOOL_NAME, SUB_AGENT_LIST_TOOL_NAME, ASK_USER_TOOL_NAME):
                continue
            if tool_name == READ_MEDIA_NAME and read_media_blocked:
                continue
            child_tools.append(tool_def)
            if tool_name in round_tool_servers:
                child_servers[tool_name] = round_tool_servers[tool_name]
                child_original_names[tool_name] = (round_tool_original_names or {}).get(tool_name, tool_name)
        from factory.agent_runtime.permission_runtime import CURRENT
        runtime = CURRENT.get()
        # 接续调用沿用历史 agent_id（同批已去重）；新派发避开同批所有 ID 生成。
        proposed_agent_id = resume_agent_id or new_agent_id(used_agent_ids)
        contexts.append(SubAgentContext(
            agent_id=runtime.child_id(tool_call_id, proposed_agent_id) if runtime else proposed_agent_id,
            parent_agent_id="main",
            parent_tool_call_id=tool_call_id,
            parent_tool_index=tool_index,
            agent_index=agent_index,
            session_id=session_id,
            task=task_text,
            initial_todo=initial_todo,
            is_resume=bool(resume_agent_id),
            resume_state=resume_state,
            tools=child_tools,
            tool_servers=child_servers,
            tool_original_names=child_original_names,
            max_rounds=limits["max_rounds"],
            timeout_seconds=limits["timeout_seconds"],
            reply_max_chars=limits["reply_max_chars"],
            reply_token_budget=reply_token_budget,
            emit_event=lambda payload: _emit_sub_agent_event(session_chat_memory, stream, payload),
            stop_checker=stop_checker,
            parent_vision_enabled=parent_vision_enabled,
            parent_round_number=parent_round_number,
            permission_runtime=runtime,
        ))
        used_agent_ids.add(contexts[-1].agent_id)
    return contexts


def is_chat_stream_running(session_id: str) -> bool:
    stream = _get_session_stream(session_id)
    return bool(stream and stream.is_running())


def get_running_chat_session_ids() -> list[str]:
    """Snapshot active inline/dispatch streams; never load history or start tasks."""
    return [sid for sid, stream in list(_SESSION_STREAMS.items()) if stream.is_running()]


# 暂停/中断后继续的内部 nudge：随 resume 请求作为 user 消息发给模型（当轮有效），
# 落盘时标记 _internal——不渲染用户气泡、不计入轮次问题/标题/索引、不进入后轮回放。
RESUME_NUDGE = "上次任务被中断了，请从停止的地方继续完成它，不要重复已经完成的工作。"
RESUMABLE_ROUND_STATUSES = frozenset({"stopped", "interrupted"})


@isolate_generation_memory
async def _run_chat_generation(
    tool_request: ChatLLMRequest,
    stream: _SessionStream,
    permission_resume_id: str | None = None,
) -> None:
    """后台独立任务：执行完整 Agent 生成循环，事件写入 stream 缓冲。"""
    # 从请求中获取 session_id
    session_id = getattr(tool_request, 'session_id', 'default')
    permission_original_request = tool_request.model_dump(exclude_unset=True)
    from factory.agent_runtime.permission_runtime import PermissionRuntime, replay_stream, DurableResults
    from memory import permission_store
    permission_resume = permission_store.load_checkpoint(permission_resume_id) if permission_resume_id else None
    # 会话级模型选择：_meta.model_selection 按角色覆盖 → 全局默认；
    # 失效覆盖发一次 warning，并将实际回退配置保存为新的会话快照。
    # ambient 覆盖仅在本 asyncio 任务上下文内生效（create_task 复制上下文，任务结束自动失效），
    # 任务内聊天/压缩模型与参数的读取（require_default_chat_config、get_role_selection 等）按会话生效
    try:
        from memory.chat_memory import resolve_session_model_selection
        effective_model_selection, model_warnings = resolve_session_model_selection(session_id, repair_invalid=True)
    except Exception as selection_exc:
        effective_model_selection, model_warnings = None, [f"会话模型选择解析失败: {selection_exc}"]
    for model_warning in model_warnings:
        selection_warning_event = {
            "warning": {"code": "MODEL_SELECTION_FALLBACK", "message": model_warning}
        }
        await _stream_emit(
            stream, f"data: {json.dumps(selection_warning_event, ensure_ascii=False)}\n\n"
        )
    set_ambient_model_selection(effective_model_selection)
    try:
        require_default_chat_config()
    except ChatModelConfigurationError as exc:
        await _stream_emit(stream, _sse_error_payload(str(exc)))
        return
    # 会话生效聊天模型的视觉能力（models.json 模型条目 vision 字段）：
    # 决定当前轮图片/视频是否解析为 base64 发送、read_media 工具是否注入。
    # 配置缺失（mock 场景/异常回退）时保守视为支持，行为与历史版本一致，
    # 不发能力警告、不拦截工具。
    chat_config_effective = require_default_chat_config()
    round_model = {}
    if isinstance(chat_config_effective, dict):
        round_model = {
            key: str(chat_config_effective[source]).strip()
            for key, source in (
                ("provider", "selected_provider_name"),
                ("name", "selected_model_name"),
                ("id", "selected_model_id"),
            )
            if chat_config_effective.get(source)
        }
        vision_enabled = bool(chat_config_effective.get("vision", False))
        # 原生文档输入能力（models.json 模型条目的 supportDocTypes）：由
        # read_document 按目标文件扩展名选择原生或文本口径，与 vision 分开判断
        raw_support_doc_types = chat_config_effective.get("support_doc_types")
        native_doc_types = (
            [str(item) for item in raw_support_doc_types]
            if isinstance(raw_support_doc_types, list)
            else []
        )
    else:
        vision_enabled = True
        native_doc_types = []
    api_type = normalize_api_type((chat_config_effective or {}).get("apiType"))
    is_messages = api_type == "messages"
    is_responses = api_type == "responses"
    tool_request.wire_protocol = api_type
    tool_request.protocol_config = chat_config_effective
    if not vision_enabled:
        vision_warning_event = {
            "warning": {
                "code": "VISION_DISABLED",
                "message": "当前模型不支持视觉（vision=false），本次消息中的图片/视频仅存档不发送，read_media 工具不可用",
            }
        }
        await _stream_emit(
            stream, f"data: {json.dumps(vision_warning_event, ensure_ascii=False)}\n\n"
        )
    await load_all_tools()
    # 计算本轮允许使用的工具：后端实时工具为唯一真相；前端仅允许传 tool_names
    (
        configured_tools,
        configured_tool_servers,
        configured_tool_original_names,
        configured_tool_name_index,
    ) = tool_registry.get_tool_registry_snapshot()
    configured_tool_by_name = {
        _tool_name_from_definition(tool_def): tool_def
        for tool_def in configured_tools
        if _tool_name_from_definition(tool_def)
    }
    requested_tool_names = getattr(tool_request, "tool_names", None)
    # 请求未携带 tool_names（None，区别于显式空列表）时回退会话工具选择：
    # _meta.tool_selection 覆盖 → mcp_servers.json 的 inputs 全局默认；
    # 前端显式传 [] 仍表示无工具模式，不受影响
    if requested_tool_names is None:
        try:
            from memory.chat_memory import resolve_session_tool_selection
            effective_selection, selection_warning = resolve_session_tool_selection(session_id)
        except Exception as selection_exc:
            effective_selection, selection_warning = None, f"会话工具选择解析失败: {selection_exc}"
        if selection_warning:
            fallback_warning_event = {
                "warning": {"code": "TOOL_SELECTION_FALLBACK", "message": selection_warning}
            }
            await _stream_emit(
                stream, f"data: {json.dumps(fallback_warning_event, ensure_ascii=False)}\n\n"
            )
        if effective_selection:
            fallback_names = tool_registry.resolve_tool_selection(
                effective_selection,
                configured_tool_servers,
                configured_tool_original_names,
            )
            if fallback_names:
                requested_tool_names = fallback_names
                tool_request.tool_names = fallback_names
    # 先初始化：未携带 tool_names（无工具模式）时下游引用（todo_requested 等）也要可用
    requested_names: list[str] = []
    if isinstance(requested_tool_names, list):
        requested_names, ambiguous_names = tool_registry.canonicalize_requested_names(
            requested_tool_names,
            configured_tool_servers,
            configured_tool_name_index,
        )
        tool_request.tool_names = requested_names
        if ambiguous_names:
            await _stream_emit(
                stream,
                f"data: {json.dumps({'warning': {'code': 'AMBIGUOUS_TOOL_NAME', 'message': '旧客户端传入了重名 MCP 工具的原始名称，无法判断所属服务，已忽略；请刷新工具列表后重新选择', 'ignored_tools': ambiguous_names}}, ensure_ascii=False)}\n\n",
            )
        if not requested_names:
            warning_event = {
                "warning": {
                    "code": "NO_TOOL_SELECTED",
                    "message": "本轮无工具模式：前端未选择任何工具（或会话显式无工具）",
                }
            }
            await _stream_emit(stream, f"data: {json.dumps(warning_event, ensure_ascii=False)}\n\n")
            round_tools = []
            round_tool_servers = {}
            round_tool_original_names = {}
        else:
            selected_tools: list[dict] = []
            selected_servers: dict[str, str] = {}
            selected_original_names: dict[str, str] = {}
            ignored_names: list[str] = []
            seen_names = set()
            for tool_name in requested_names:
                if tool_name in seen_names:
                    continue
                seen_names.add(tool_name)
                if is_builtin_tool(tool_name):
                    continue
                real_tool = configured_tool_by_name.get(tool_name)
                if real_tool is None:
                    ignored_names.append(tool_name)
                    continue
                selected_tools.append(real_tool)
                if tool_name in configured_tool_servers:
                    selected_servers[tool_name] = configured_tool_servers[tool_name]
                    selected_original_names[tool_name] = configured_tool_original_names.get(tool_name, tool_name)
            if ignored_names:
                warning_event = {
                    "warning": {
                        "code": "UNKNOWN_TOOL_IGNORED",
                        "message": "前端传入了未注册工具名，已忽略",
                        "ignored_tools": ignored_names,
                    }
                }
                await _stream_emit(stream, f"data: {json.dumps(warning_event, ensure_ascii=False)}\n\n")
            round_tools = selected_tools
            round_tool_servers = selected_servers
            round_tool_original_names = selected_original_names
    else:
        warning_event = {
            "warning": {
                "code": "NO_TOOL_SELECTED",
                "message": "缺少 tool_names 字段，已按无工具模式继续",
            }
        }
        await _stream_emit(stream, f"data: {json.dumps(warning_event, ensure_ascii=False)}\n\n")
        round_tools = []
        round_tool_servers = {}
        round_tool_original_names = {}
    # 用户在工具选择中勾选的内置工具即注入，即使未选择任何 MCP 工具；
    # 未选择的内置工具不会因为其他工具启用而自动暴露。
    todo_requested = TODO_TOOL_NAME in (requested_names or [])
    ask_requested = ASK_USER_TOOL_NAME in (requested_names or [])
    write_file_requested = WRITE_FILE_NAME in (requested_names or [])
    edit_file_requested = EDIT_FILE_NAME in (requested_names or [])
    read_file_requested = READ_FILE_NAME in (requested_names or [])
    search_files_requested = SEARCH_FILES_NAME in (requested_names or [])
    run_command_requested = RUN_COMMAND_NAME in (requested_names or [])
    read_media_requested = READ_MEDIA_NAME in (requested_names or [])
    read_document_requested = READ_DOCUMENT_NAME in (requested_names or [])
    # 模型不支持视觉时 read_media 一律不注入（即使前端勾选/选择快照里带上）：
    # 工具能力由后端会话生效模型决定，前端仅为展示口径
    read_media_requested = read_media_requested and vision_enabled
    sub_agent_requested = (
        SUB_AGENT_TOOL_NAME in (requested_names or [])
        and load_var("SUB_AGENT_ENABLED", DEFAULT_SUB_AGENT_ENABLED)
    )
    # 会话上传文件用于构建文件清单；read_document 是否可用由用户工具选择决定。
    session_file_memory = await get_file_memory_manager(session_id)
    try:
        uploaded_file_count = session_file_memory.count_file_memory()
    except Exception:
        uploaded_file_count = 0
    round_tools, round_tool_servers = inject_builtin_tools(
        round_tools, round_tool_servers, include_todo=todo_requested,
        include_ask_user=ask_requested,
        include_write_file=write_file_requested,
        include_edit_file=edit_file_requested,
        include_apply_patch=APPLY_PATCH_NAME in (requested_names or []),
        include_read_file=read_file_requested,
        include_search_files=search_files_requested,
        include_run_command=run_command_requested,
        default_command_shell=resolve_default_command_shell(session_id),
        include_read_media=read_media_requested,
        include_read_document=read_document_requested,
        include_sub_agent=sub_agent_requested,
    )
    tool_request.tools = round_tools or None
    messages: List[dict] = []
    for message in tool_request.messages or []:
        if hasattr(message, "model_dump"):
            msg = message.model_dump(exclude_none=True)
        elif hasattr(message, "dict"):
            msg = message.dict(exclude_none=True)
        else:
            msg = message
        if isinstance(msg, dict):
            msg = {k: v for k, v in msg.items() if v is not None}
        messages.append(msg)
    incoming_messages = list(messages)
    # 聊天记录，用于记录历史聊天所有信息
    session_chat_memory = await get_chat_memory_manager(session_id)
    # 写令牌：本轮拥有唯一的 epoch；用户停止时主进程 revoke 后，本轮遗留
    # 写入（迟到工具返回/子 agent 上报、300s 后才回来的 MCP 工具）会被丢弃。
    # worker 模式：主进程派发前已写 dispatch 戳，这里收养（epoch 不变）；
    # inline 模式无派发戳，此处新建。
    # 拿不到会话文件路径（如单测的轻量 stub）时跳过令牌：不阻断生成路径。
    from factory.agent_runtime.round_lease import adopt_dispatch_lease, lease_path_for, stamp_round_lease
    lease_file = getattr(session_chat_memory, "_file_path", None)
    if lease_file is not None:
        lease_path = lease_path_for(lease_file)
        round_lease = adopt_dispatch_lease(lease_path, session_id)
        if round_lease is None:
            # inline 模式，或 worker 未拿到派发戳：本进程新建（覆盖上轮遗留标记）
            round_lease = stamp_round_lease(lease_path, session_id)
        if round_lease.revoked():
            # 用户已在「派发后、生成开始前」点了停止：立即结束，不写任何历史。
            logger.info(f"会话 [{session_id}] 轮次在派发后被停止（epoch={round_lease.epoch}），跳过生成")
            return
        session_chat_memory._round_lease = round_lease
        if stream is not None:
            stream.round_lease = round_lease
    from security.authorization import execution_active
    stop_checker = lambda: bool(getattr(stream, "stop_requested", False) or getattr(stream, "user_stop_requested", False)
                                or not execution_active(session_id))  # noqa: E731
    async def permission_emit(event):
        await session_chat_memory.add_chat_history(event)
        await _stream_emit(stream, "data: " + json.dumps(event, ensure_ascii=False) + "\n\n")
    permission_runtime = PermissionRuntime(
        session_id, permission_original_request,
        permission_emit,
        stop_checker, resume_id=permission_resume_id,
    )
    if permission_resume:
        pending = permission_resume.get("pending_round")
        try:
            latest_pending = json.loads(session_chat_memory._pending_checkpoint_path.read_text(encoding="utf-8"))
            if latest_pending.get("event") == "chat_round":
                pending = latest_pending
        except (OSError, ValueError):
            pass
        session_chat_memory._round_store.pending_round = pending
        resumed_usage = pending.get("usage_total") if isinstance(pending, dict) else None
        if isinstance(resumed_usage, dict):
            stream.live_round_usage_total = copy.deepcopy(resumed_usage)
    if not is_responses:
        from chat.protocols.responses_store import load_state, invalidate
        remote_state = load_state(session_id)
        if remote_state.get("head_response_id") or remote_state.get("pending_compaction_ref") or remote_state.get("pending_request_ref"):
            invalidate(session_id, "会话使用其他接口，之后按本地历史重新同步")
    # 编辑重发（target_round）：设置原地重跑目标轮次号。此后：
    # - 轮次收尾替换历史第 N 轮条目而非追加（add_chat_history / stop_current_round）；
    # - 上下文历史截到第 N-1 轮；被摘要覆盖的目标轮在替换落盘后以原文补充，
    #   未受影响的摘要块保留，受影响块在下一次请求前重建；
    # - 版本链 round 标注仍为 N（get_current_round_number 覆盖）。
    request_target_round = getattr(tool_request, "target_round", None)
    if request_target_round is not None:
        session_chat_memory.set_target_round(request_target_round)
        # 若目标轮处于摘要覆盖范围，get_context_messages 会在本次编辑请求中
        # 临时避开越过截断点的摘要；轮次落盘后原文补充索引供后续请求使用。
        try:
            await _stream_emit(
                stream,
                f"data: {json.dumps({'target_round': int(request_target_round)}, ensure_ascii=False)}\n\n",
            )
        except Exception:
            pass
    # 插入对话（ask_user 再答或历史消息前手动插入）：新轮落在第 N 轮之后，
    # N=0 表示首轮之前；请求上下文只取前 N 轮。若摘要游标越过此边界，
    # 仅本次请求临时避开摘要；收尾时平移轮次索引并保留摘要快照。
    request_insert_round = getattr(tool_request, "insert_round", None)
    if request_insert_round is not None:
        session_chat_memory.set_insert_round(request_insert_round)
        try:
            await _stream_emit(
                stream,
                f"data: {json.dumps({'insert_round': int(request_insert_round)}, ensure_ascii=False)}\n\n",
            )
        except Exception:
            pass
    # V2 文件版本链：本任务所属轮次号（任务开始时取一次；工具入链时统一标注）。
    # 此刻新轮尚未落盘，"已收尾轮次数 + 1" 正好是本轮序号。
    try:
        current_round_number = await session_chat_memory.get_current_round_number()
    except Exception as round_error:
        logger.warning(f"获取轮次号失败（版本链按 round=0 记录）: {round_error}")
        current_round_number = 0
    # 父循环、模型请求、工具和子任务共享当前生成任务的停止信号。
    if is_responses:
        from .agent_runtime.responses_context import start_turn
        from chat.protocols.responses_store import load_state, source_key, invalidate
        # Pre-generation history compression covers the previous remote head,
        # not the new question, which will first be sent by the normal call.
        tool_request.responses_context = start_turn(incoming_messages, start_index=len(incoming_messages))
        tool_request.responses_context["stop_checker"] = stop_checker
        remote_state = load_state(session_id)
        if request_target_round is not None or request_insert_round is not None:
            invalidate(session_id, "历史编辑或插入，按有效前缀重新建立链")
            # 原生远端链含旧轮/未来消息，必须失效；本地摘要由历史位置边界
            # 决定是否可复用。无条件清空会把小上下文膨胀回整段原文。
        elif remote_state.get("source_key") and remote_state["source_key"] != source_key(chat_config_effective):
            invalidate(session_id, "模型、端点或账户已变化，按本地上下文重新建立链")
    permission_final_state = "failed"
    try:
        from memory import task_cost_store
        from .agent_runtime.task_costs import BudgetTracker
        baseline = None
        if not task_cost_store.has_session(session_id):
            baseline = task_cost_store.legacy_baseline(
                await session_chat_memory.get_file_text(), await session_chat_memory.get_session_meta())
        task_cost_store.create_task(permission_runtime.id, session_id, baseline=baseline, round_no=current_round_number)
        async def cost_emit(event):
            await _stream_emit(stream, "data: " + json.dumps(event, ensure_ascii=False) + "\n\n")
        permission_runtime.costs = BudgetTracker(permission_runtime.id, session_id, stop_checker, cost_emit, permission_runtime)
        await permission_runtime.costs.notify()
        permission_runtime.bind_config("main", {"model": chat_config_effective, "servers": round_tool_servers, "original_names": round_tool_original_names, "tools": round_tools})
        # 轮次开始事件：三种发送路径统一确认最终轮次号。target_round /
        # insert_round 只是请求的编辑位置，不能代替前端实时流的轮次身份。前端据此给
        # 本轮提问气泡就地补挂编辑/删除入口，不再依赖收尾整段重载（否则最后
        # 完成的一轮要切走再切回才有操作入口）。轮次可能因覆盖式回答截断而
        # 偏移，事件统一推迟到截断后发送；失败路径不发送（前端走失败重载兜底）
        # 覆盖式重新回答：新消息是对最新 ask_user 提问的回答时，先截断该提问
        # 轮之后的旧回答轮，保证一个问题只有一个答案轮次。截断方法内置保护：
        # 提问轮之后若已开启普通新任务（非回答轮），则不动历史按追加处理。
        try:
            latest_answer_text = ""
            for msg in reversed(incoming_messages):
                if isinstance(msg, dict) and msg.get("role") == "user":
                    latest_answer_text = content_part_to_text(
                        msg.get("content"), include_media_labels=False
                    ).strip()
                    break
            if latest_answer_text.startswith(ASK_ANSWER_PREFIX):
                removed_rounds = await session_chat_memory.truncate_rounds_for_reanswer()
                if removed_rounds:
                    logger.info(f"覆盖式重新回答：已截断提问后的 {removed_rounds} 个旧轮次")
                    if is_responses:
                        from chat.protocols.responses_store import invalidate
                        invalidate(session_id, "覆盖式重新回答已截断历史")
                        # truncate_rounds_for_reanswer 已同步摘要锚点，保留其有效结果。
        except Exception as trunc_error:
            logger.warning(f"覆盖式回答截断失败（按追加处理）: {trunc_error}")
        # 覆盖式截断后重新取得最终轮次号，刷新附接的 marker 同步携带，才能按轮
        # 收养历史中的用量行，而不误合并相邻轮次。
        live_round_no = current_round_number
        try:
            live_round_no = await session_chat_memory.get_current_round_number()
        except Exception as round_emit_error:
            logger.warning(f"当前轮次标记发送失败（前端走重载兜底）: {round_emit_error}")
        use_backend_history = parse_bool_like(
            getattr(tool_request, "use_backend_history", None),
            parse_bool_like(load_var("USE_BACKEND_HISTORY", "true"), True)
        )
        # 历史轮次窗口（HISTORY_COMPACT_KEEP_ROUNDS / BACKEND_HISTORY_ROUNDS）已废弃：
        # 历史规模由压缩阈值与历史压缩目标控制，未压缩轮次全部回传、不按轮数截断。
        backend_history_rounds = 0
        history_compaction_settings = load_context_compaction_settings()
        frontend_history_provided = frontend_provides_full_history(incoming_messages)
        if frontend_history_provided:
            # 旧客户端可能把完整历史一并提交；只保留最后一个用户问题开始的当前任务，
            # 历史部分统一从后端累计摘要重建，避免原始轮次绕过摘要-only 策略。
            current_start = _find_current_round_start(messages)
            if current_start is None:
                messages = []
                incoming_messages = []
            else:
                messages = messages[current_start:]
                incoming_messages = list(messages)
            logger.info("检测到前端完整历史，已丢弃历史部分并改用后端累计摘要")
        # 检查是否存在系统提示词，添加一些提示。
        # runtime_sys_text 为任务级运行时附加文本（工作路径+系统提示），
        # 任务内历史重建（压缩后）与降级链重建候选消息时复用同一份文本。
        # 主 system 必须先于后端历史拼接合成：拼接后 messages[0] 会是后端的
        # 【历史压缩摘要】system 消息，不能把运行时文本追加给它，否则 persona 缺位。
        # read_media 使用指引按本轮真实注入状态条件化（用户勾选且模型支持视觉）：
        # 提示词提及的工具必须与请求 tools 字段一致，未注入不得提及。
        runtime_sys_text = build_runtime_system_text(
            include_read_media_note=read_media_requested,
        )
        if messages and isinstance(messages[0], dict) and messages[0].get("role") == "system":
            messages[0]["content"] += runtime_sys_text
        else:
            messages.insert(0, {
                "role": "system",
                "content": (
                    "你是一个聪明的助手，正在使用 Ytools 程序帮忙用户，你需要自行判断是否需要调用工具；工具结果直接返回给你，请结合结果继续任务，并根据用户使用的语言回答用户问题。\n"
                    + runtime_sys_text
                ),
            })
        latest_user_message = None
        latest_user_text = ""
        for msg in reversed(incoming_messages):
            if isinstance(msg, dict) and msg.get("role") == "user":
                # 多模态消息 content 为部件列表：取文本部件作为问题文本，
                # 原始消息（含 media:// 媒体引用）原样落盘
                latest_user_text = content_part_to_text(
                    msg.get("content"), include_media_labels=False
                ).strip()
                # 纯媒体提问（无文本）但带引用快照时同样挂到本轮：
                # 引用快照仍需落盘、随回放 marker 下发并进入模型视图
                if latest_user_text or msg.get("quotes") or msg.get("content"):
                    latest_user_message = msg
                break
        if latest_user_message:
            # 引用快照（选中文本引用到提问，见 docs/quote_selection.md）：
            # 先按容错口径规整；历史视图（JSONL）保存原始 content + 规范化
            # quotes（供回放/编辑/复制），模型视图在下面把 <quote_list> 前置
            # 进该条 user 消息的 content（当前轮请求与压缩源共用同一序列化）。
            latest_user_quotes = normalize_quotes(
                latest_user_message.get("quotes"), strict=False
            )
            history_message = dict(latest_user_message)
            # 暂停/中断后继续：内部 nudge 照常开轮，但标记 _internal——展示层
            # 不渲染用户气泡，问题/标题/索引/后轮回放统一跳过（当轮模型请求保留）。
            is_resume_nudge = bool(getattr(tool_request, "resume", False))
            if is_resume_nudge:
                history_message["_internal"] = True
            if latest_user_quotes:
                history_message["quotes"] = latest_user_quotes
            else:
                history_message.pop("quotes", None)
            if not permission_resume:
                await session_chat_memory.add_chat_history(history_message)
            if round_model:
                # 本轮生效聊天模型（provider/name/id）：唯一下发通道。
                # round_started 只确认轮次身份，模型名统一由本帧提供；
                # 三条路径均于提问落盘后推送，前端统一按此更新显示。
                # 同步写入 stream：round_model 帧在回放起点之前，附接消费端
                # 收不到，必须随回放 marker 携带（与 live_round_no 同一思路）。
                # getattr 防御：测试替身等最小 stream 桩可能没有该属性
                if hasattr(stream, "live_round_model"):
                    stream.live_round_model = dict(round_model)
                await session_chat_memory.set_current_round_model(round_model)
                await _stream_emit(
                    stream,
                    f"data: {json.dumps({'round_model': round_model}, ensure_ascii=False)}\n\n",
                )
            if not stream.question_text and not is_resume_nudge:
                stream.question_text = latest_user_text
            # 提问原始部件（多模态时含 media:// 引用）保存副本供回放补气泡：
            # 必须在下方 resolve_message_media_refs 就地改写为 base64 之前克隆，
            # 否则副本会被污染成巨型 data URL（仅引用串很小）。
            # getattr 防御：测试替身等最小 stream 桩可能没有该属性
            # 续跑轮无用户气泡：跳过部件快照，回放 marker 不补建提问气泡。
            if getattr(stream, "question_parts", None) is None and not is_resume_nudge:
                stream.question_parts = _normalize_question_parts(
                    latest_user_message.get("content")
                )
            # 回放 marker 携带引用快照：刷新重连后重建引用卡片（与提问部件
            # 同源，均为落盘/改写前的原始快照）
            if latest_user_quotes and getattr(stream, "question_quotes", None) is None:
                stream.question_quotes = latest_user_quotes
            # 模型视图：<quote_list> 前置到问题正文（多模态消息作为第一个 text
            # 部件），并从运行时消息移除自定义 quotes 字段——发给上游的请求
            # 只含标准字段（chat_runtime.copy_for_request 另有兜底剥离）
            if latest_user_quotes:
                latest_user_message["content"] = content_with_quotes(
                    latest_user_message.get("content"), latest_user_quotes
                )
                latest_user_message.pop("quotes", None)
        # 只有提问检查点已保存，才对外确认轮次编号；耗时预处理被停止后仍可编辑。
        if latest_user_message is not None and live_round_no > 0:
            stream.live_round_no = int(live_round_no)
            # 轮次开始墙钟：回放重建的 DOM 节点时间戳都是“现在”，前端计时需
            # 要真实起点兜底（否则刷新一次就从 1s 重计）。worker 模式经 evt
            # 队列同步到主进程（见 live_round_started_at 属性/事件）。
            stream.live_round_started_at_ms = int(time.time() * 1000)
            await _stream_emit(stream, f"data: {json.dumps({'round_started': {'round': int(live_round_no)}}, ensure_ascii=False)}\n\n")
        # 从提问落盘后的准备阶段开始回放，首调用超窗时的压缩/错误也属于
        # 当前轮，不能等进入模型循环才记录起点，否则完整重建会丢掉这些卡片。
        stream.set_round_start()
        if use_backend_history and not permission_resume:
            try:
                # 中断恢复：上次任务可能在压缩进行到一半时被终止（无 done 信号）。
                # 压缩结果采用"完成后一次性写入"，中断不会留下半成品数据——
                # 此处把孤儿 start 标记为 aborted（前端失效对应条目）。
                for orphan in await session_chat_memory.find_orphan_compaction_events():
                    await session_chat_memory.mark_compaction_aborted(orphan)
                    logger.info(f"检测到未完成的压缩（scope={orphan.get('scope')}，"
                        f"开始于 {orphan.get('timestamp')}），本次将重新压缩")
            except Exception as exc:
                logger.warning(f"压缩中断状态检查失败：{exc}")
            try:
                # 原地重跑（target_round）/回答插入（insert_round）跳过前置
                # 压缩：压缩会以当前盘上历史（旧版第 N 轮仍在）为源更新摘要
                # 游标，违背截断语义；本轮上下文已由保留摘要+截断拼装覆盖，
                # 收尾替换/插入后下次普通发送再基于新状态重建
                from .agent_runtime.history_summary_repair import repair_history_summary_if_needed
                await repair_history_summary_if_needed(session_chat_memory, tool_request,
                    settings=history_compaction_settings,
                    event_emitter=lambda payload: _emit_compaction_event(stream, session_chat_memory, payload))
                if request_target_round is None and request_insert_round is None:
                    await compact_session_history_if_needed(
                        session_chat_memory,
                        tool_request,
                        settings=history_compaction_settings,
                        event_emitter=lambda payload: _emit_compaction_event(stream, session_chat_memory, payload),
                        # 触发来源 = 任务开始自动（历史超阈值或未压缩轮次超保护）
                        trigger_reason="auto",
                    )
            except ContextCompactionError as exc:
                # 压缩模型与聊天模型均失败：终止任务，不回退到原始历史。
                detail = f"上下文压缩失败，任务已终止：{exc}"
                logger.error(f"{detail}")
                stream.stop_requested = True
                await _stream_emit(stream, _sse_error_payload(detail))
                return
            except Exception as exc:
                detail = f"上下文历史压缩失败，任务已终止：{exc}"
                logger.error(f"{detail}")
                stream.stop_requested = True
                await _stream_emit(stream, _sse_error_payload(detail))
                return
            backend_messages = await session_chat_memory.get_context_messages(
                max_rounds=backend_history_rounds,
                # 续跑：被续轮次的用户媒体保留完整部件（发送前解析），等价于未停止
                retain_stopped_round_media=bool(getattr(tool_request, "resume", False)),
            )
            if backend_messages:
                # 主 system 保持在首位：累计摘要/最近问题/历史轮次排在其后
                messages = [messages[0]] + backend_messages + messages[1:]
                logger.info(f"已拼接累计摘要和最近问题（消息 {len(backend_messages)} 条）")
        # read_media 的 media:// 引用常规集合（当前任务轮用户消息中出现的引用）；
        # 当前策略：工具由用户提供、无安全边界——该集合仅作为 media:// 引用的
        # 常规过滤传给 execute_read_media（本地/网络来源不在此列、不受过滤）。
        # 注意：必须在下方 resolve_message_media_refs 之前收集——该解析会把
        # media:// 就地改写为 data:/base64，改写后再扫描将永远得到空集。
        try:
            current_task_media_references = collect_media_references(messages)
        except Exception as media_collect_error:
            current_task_media_references = []
            logger.warning(f"当前任务媒体引用收集失败（read_media 将不可用）: {media_collect_error}")
        # 多媒体引用解析：仅解析当前轮消息 content 列表里的 media:// 引用为
        # 上游可用的 data URL / base64（image_url.url；input_audio.data 为纯
        # base64）。历史轮次用户消息为纯文本口径（媒体部件为 [图片 media://…]
        # 等带引用的占位标注，见 chat_history_format/file_memory），不回传图片
        # 数据；已压缩轮次（摘要/问题索引）不携带媒体。用户消息此刻已按原始
        # 引用落盘，历史 JSONL 不会膨胀。
        # 模型不支持视觉（vision=false）时媒体部件不解析 base64，就地替换为
        # 带引用的文本占位（图片仅存档，不发图片数据）。
        try:
            unresolved_media = await asyncio.to_thread(
                resolve_message_media_refs, session_id, messages, vision_enabled=vision_enabled,
                media_limits=get_media_limits(chat_config_effective),
                **({"api_type": api_type} if api_type in {"messages", "responses"} else {}),
            )
            if unresolved_media:
                logger.warning(f"{len(unresolved_media)} 个媒体引用解析失败（文件缺失或非法），"
                    f"已原样保留: {unresolved_media[:3]}")
        except Exception as media_error:
            logger.warning(f"媒体引用解析失败（按原始引用发送）: {media_error}")
        # 这里做文件处理：注入「文件清单」（普通文本文件小文件内联全文 / 大文件
        # 节选开头 +（启用时）read_document 按需读取提示；启用原生读取时原生候选只显示索引），替换旧版全量拼接。清单受
        # 总预算约束（memory.file_memory.FILE_MEMORY_TOTAL_MAX_CHARS），不再
        # 随文件体积无限膨胀；需要文件其余内容时模型调用 read_document 分页读取。
        file_manifest_suffix = ""
        # 当前生效的文件块文本：重建降级候选消息时按此复现系统提示内容
        active_file_block = ""
        if uploaded_file_count > 0:
            try:
                file_manifest_suffix = session_file_memory.get_file_memory_manifest(
                    read_document_available=read_document_requested,
                    native_doc_types=native_doc_types,
                )
            except Exception as manifest_error:
                logger.warning(f"文件清单构建失败（跳过文件注入）: {manifest_error}")
                file_manifest_suffix = ""
            if file_manifest_suffix:
                active_file_block = file_manifest_suffix
                messages[0]["content"] += file_manifest_suffix
        # 不在首轮或每轮自动发送原生文档。清单只提供文件索引；模型确需原文时
        # 调用 read_document(mode="native")，对应文件只在紧接着的一次请求中发送。
        # 当前计划由最近一次真实的 todo 调用/完整结果提供，不拼入系统提示。
        # 跨轮历史已被摘要替换时，从落盘原始交互恢复该记录（遵守历史位置截断）。
        todo_context = TodoContext()
        if use_backend_history and not permission_resume:
            getter = getattr(session_chat_memory, "get_latest_todo_exchange", None)
            if callable(getter):
                try:
                    todo_context = TodoContext(await getter())
                except Exception as todo_history_error:
                    logger.warning(f"最近计划交互恢复失败（保留现有请求记录）：{todo_history_error}")
        todo_context.sync(messages)
        # P1：首次模型调用前的上下文预算检查。
        # 组装完系统提示/文件内容后，预估整个请求上下文（消息+工具定义）；
        # 超窗请求直接发往上游只会得到 400 或静默截断，这里先诊断并按需降级。
        # 基准使用模型窗口（硬限制）；单轮压缩阈值（窗口×比例）由任务内压缩负责。
        try:
            first_call_tokens = estimate_send_context_tokens(messages, tool_request.tools)
            model_window = resolve_model_max_input_tokens(default=8192)
            if first_call_tokens > model_window:
                logger.warning(f"首次模型调用上下文 {first_call_tokens} tokens 超过模型窗口 {model_window}")
                if file_manifest_suffix:
                    # 文件清单已按预算构建（小文件内联/大文件节选）；仍超窗时
                    # 进一步降级为「文件索引」（仅文件名/类型/大小 + 读取提示）。
                    downgraded_text = session_file_memory.get_file_memory_index(
                        read_document_available=read_document_requested,
                    )
                    if messages[0]["content"].endswith(file_manifest_suffix):
                        messages[0]["content"] = messages[0]["content"][:-len(file_manifest_suffix)]
                    if downgraded_text:
                        messages[0]["content"] += downgraded_text
                    downgraded_tokens = estimate_send_context_tokens(messages, tool_request.tools)
                    active_file_block = downgraded_text if downgraded_text else ""
                    logger.warning(f"文件清单已降级为文件索引：{first_call_tokens} -> {downgraded_tokens} tokens")
                    warning_event = {
                        "warning": {
                            "code": "CONTEXT_BUDGET_FILE_DOWNGRADED",
                            "message": (
                                f"上传文件内容超过模型窗口预算（{first_call_tokens} > {model_window} tokens），"
                                "已降级为文件索引（仅文件名），模型可按需读取文件内容。"
                            ),
                        }
                    }
                    await _stream_emit(stream, f"data: {json.dumps(warning_event, ensure_ascii=False)}\n\n")
                    first_call_tokens = downgraded_tokens
                if first_call_tokens > model_window:
                    # ===== 切换到更小窗口模型后的历史降级链 =====
                    # 强制跨轮压缩：预算按实际可用空间计算（窗口-系统-文件-当前请求-
                    # 工具定义-安全余量），把全部历史纳入累计摘要，不再回传原始轮次。
                    system_tokens = estimate_message_tokens(messages[0])
                    tools_tokens = estimate_tool_definition_tokens(tool_request.tools)
                    frontend_tokens = estimate_messages_tokens(
                        messages[max(0, len(messages) - len(incoming_messages)):]
                    )
                    history_allowance = max(
                        1024,
                        model_window - system_tokens - tools_tokens - frontend_tokens
                        - max(1024, model_window // 16),
                    )
                    # 设了历史压缩目标时以其为准（更激进）：首调用降级同样服务
                    # 于"降低后续单次输入成本"，而不是只求塞进窗口
                    first_call_target = resolve_history_target_tokens(
                        load_context_compaction_settings()
                    )
                    if first_call_target > 0:
                        history_allowance = min(history_allowance, first_call_target)
                    try:
                        await compact_session_history_if_needed(
                            session_chat_memory,
                            tool_request,
                            budget_tokens=history_allowance,
                            enforce=True,
                            force_all=True,
                            event_emitter=lambda payload: _emit_compaction_event(stream, session_chat_memory, payload),
                            # 触发来源 = 首调用超窗降级（全量上下文 > 模型窗口）
                            trigger_reason="first_call",
                            trigger_context_tokens=first_call_tokens,
                            trigger_threshold=model_window,
                        )
                    except ContextCompactionError as exc:
                        # 压缩模型与聊天模型均失败：终止任务，不再走后续降级
                        detail = f"上下文压缩失败（聊天模型重试仍不可用），任务已终止：{exc}"
                        logger.error(f"{detail}")
                        stream.stop_requested = True
                        await _stream_emit(stream, _sse_error_payload(detail))
                        return
                    except Exception as exc:
                        detail = f"强制历史压缩失败，任务已终止：{exc}"
                        logger.error(f"{detail}")
                        stream.stop_requested = True
                        await _stream_emit(stream, _sse_error_payload(detail))
                        return

                    # 继续用累计摘要视图重建候选；runtime_sys_text / active_file_block
                    # 复用任务级变量，不能回退为原始历史轮次。
                    def _assemble_candidate(backend_msgs: list[dict[str, Any]]) -> list[dict[str, Any]]:
                        # 复用任务已合成的主 system（persona+运行时文本+文件块，
                        # 含预算降级后的版本）：摘要/最近问题排在其后，
                        # 不再把运行时文本混入【历史压缩摘要】消息。
                        if (
                            messages
                            and isinstance(messages[0], dict)
                            and messages[0].get("role") == "system"
                        ):
                            main_system = copy.deepcopy(messages[0])
                        else:
                            main_system = {
                                "role": "system",
                                "content": (
                                    "你是一个聪明的助手，正在使用 Ytools 程序帮忙用户，你需要自行判断是否需要调用工具；工具结果直接返回给你，请结合结果继续任务，并根据用户使用的语言回答用户问题。\n"
                                    + runtime_sys_text
                                    + active_file_block
                                ),
                            }
                        return [main_system] + list(backend_msgs or []) + copy.deepcopy(incoming_messages)

                    degraded_messages = None
                    question_budgets = (10_000, 5_000, 2_000, 1_000, 256)
                    for question_budget in question_budgets:
                        candidate_backend = await session_chat_memory.get_context_messages(
                            max_rounds=backend_history_rounds,
                            recent_questions_token_budget=question_budget,
                            retain_stopped_round_media=bool(getattr(tool_request, "resume", False)),
                        )
                        candidate = _assemble_candidate(candidate_backend)
                        candidate_tokens = estimate_send_context_tokens(candidate, tool_request.tools)
                        if candidate_tokens <= model_window:
                            degraded_messages = candidate
                            if question_budget != question_budgets[0]:
                                logger.info("摘要上下文已按窗口收紧最近问题索引")
                            break
                    if degraded_messages is not None:
                        messages = degraded_messages
                        if bool(getattr(tool_request, "resume", False)):
                            # 降级重建的后端历史是新拉取的：续跑保留的媒体引用尚未解析
                            # （主流程的解析发生在预算检查之前），此处补解析；已解析
                            # 部件幂等保留（data:/http 原样透传）。
                            try:
                                await asyncio.to_thread(
                                    resolve_message_media_refs, session_id, messages, vision_enabled=vision_enabled,
                                    media_limits=get_media_limits(chat_config_effective),
                                    **({"api_type": api_type} if api_type in {"messages", "responses"} else {}),
                                )
                            except Exception as media_error:
                                logger.warning(f"降级上下文媒体引用解析失败（按原始引用发送）: {media_error}")
                        first_call_tokens = estimate_send_context_tokens(messages, tool_request.tools)
                        history_tokens = max(
                            0, first_call_tokens - system_tokens - tools_tokens - frontend_tokens
                        )
                        logger.info(f"首次模型调用上下文已按新模型窗口降级："
                            f"{first_call_tokens} tokens（摘要-only，最近问题预算已收紧，"
                            f"后端历史约 {history_tokens} tokens）")
                    else:
                        # 错误展示最后实际候选的规模，不能继续显示压缩前的旧数字。
                        remaining_history_tokens = estimate_send_context_tokens(candidate_backend)
                        detail = (
                            f"压缩后首次模型调用上下文预估 {candidate_tokens} tokens"
                            f"（压缩前 {first_call_tokens} tokens），"
                            f"超过模型窗口 {model_window} tokens。"
                            f"组成：系统提示+文件 {system_tokens}、后端历史 "
                            f"{remaining_history_tokens}、"
                            f"当前请求 {frontend_tokens}、工具定义 {tools_tokens}。"
                            "已尝试强制压缩历史并收紧最近问题索引仍无法放入窗口，"
                            "请清理上传文件或开启新会话后重试。"
                        )
                        logger.error(f"{detail}")
                        await _stream_emit(stream, _sse_error_payload(detail))
                        return
        except Exception as exc:
            logger.warning(f"首次调用预算检查跳过：{exc}")
        # 超大工具结果拒绝策略（仅任务内解析一次）：
        # 阈值 = min(聊天窗口, 压缩窗口) × 系数，连续超长达到上限后终止任务
        compaction_settings = load_context_compaction_settings()
        oversized_result_threshold = resolve_oversized_result_token_threshold(compaction_settings)
        # 任务内上下文预算管理阈值：与跨轮压缩统一使用 trigger_ratio
        context_compaction_threshold = resolve_context_compaction_threshold(compaction_settings)
        max_oversized_rejections = compaction_settings.max_oversized_rejections
        consecutive_oversized_count = 0

        # 运行中注入的用户消息（消息引导）：每轮检查点取出，作为新一轮
        # 用户消息追加到上下文并落盘；模型在下一轮调用时即可看到。
        # worker 模式 stream=_WorkerStreamAdapter、inline 模式 stream=_SessionStream，
        # 两者均提供 pop_injected_message()（鸭子类型，缺省跳过）。
        async def _consume_injected_message() -> bool:
            """取出一条注入消息加入上下文/落盘/推 SSE；队列为空返回 False。

            两个调用时机：每轮循环顶部（工具结果处理完毕后），以及任务
            收尾检查点（模型未调用工具、准备结束任务前）——后者保证注入
            消息在当前 SSE 结束后立即开启下一轮请求，而不是等到任务结束。
            """
            pop_injected = getattr(stream, "pop_injected_message", None)
            injected_message = pop_injected() if callable(pop_injected) else None
            if not (isinstance(injected_message, dict) and injected_message.get("content")):
                return False
            todo_loop_guard.reset()
            # 新的用户消息到达：此前注入的原生文档数据转文本占位
            # （「[文档 名字]」）——原始文件仍在会话目录，模型可再次调用
            # read_document 原生读取或用 read_file 读文本
            retire_native_document_parts(messages)
            raw_content = copy.deepcopy(injected_message.get("content"))
            inject_text = content_part_to_text(raw_content, include_media_labels=False).strip()
            quotes = normalize_quotes(injected_message.get("quotes"))
            # 落盘与 SSE 帧共用同一时间戳：实时气泡与刷新后的历史回放显示一致
            from util.timestamp_utils import now_str
            injected_ts = now_str()
            history_message = {"role": "user", "content": raw_content, "timestamp": injected_ts}
            if quotes:
                history_message["quotes"] = quotes
            # 先按 media:// 引用保存原始消息，图片数据只进入模型运行时副本。
            await session_chat_memory.add_chat_history(history_message)
            model_message = {"role": "user", "content": copy.deepcopy(raw_content), "_internal": True}
            current_task_media_references.extend(
                ref for ref in collect_media_references([model_message])
                if ref not in current_task_media_references
            )
            if quotes:
                model_message["content"] = content_with_quotes(model_message["content"], quotes)
            unresolved = resolve_message_media_refs(session_id, [model_message], vision_enabled=vision_enabled,
                                                     media_limits=get_media_limits(chat_config_effective),
                                                     **({"api_type": api_type} if api_type in {"messages", "responses"} else {}))
            if unresolved:
                logger.warning(f"引导消息有 {len(unresolved)} 个媒体引用解析失败")
            messages.append(model_message)
            # 帧携带轮次号与落盘时间戳：前端消费时就地打 data-round/_editData
            # 并挂「删除/插入对话/复制/编辑」操作行与时间戳，不必等刷新回放。
            # 轮次号取 stream.live_round_no（round_started 确认时写入；worker
            # 模式经事件同步），未确认时缺省，前端等收尾重载随历史回放补挂。
            injected_payload = {
                "event": "message_injected", "text": inject_text, "content": raw_content,
                "quotes": quotes, "message_id": injected_message.get("message_id"),
                "timestamp": injected_ts,
            }
            injected_round = getattr(stream, "live_round_no", None)
            if isinstance(injected_round, int) and injected_round > 0:
                injected_payload["round"] = injected_round
            # 轮内事件下标：刚追加的用户消息必为 pending 轮 events 末条。
            # 前端据此打「引导消息」标记——删除入口只删该消息本身而非整轮。
            try:
                round_store = getattr(session_chat_memory, "_round_store", None)
                pending_events = (round_store.pending_round or {}).get("events") if round_store else None
                if isinstance(pending_events, list) and pending_events:
                    injected_payload["event_index"] = len(pending_events) - 1
            except Exception:
                pass
            await _stream_emit(
                stream,
                f"data: {json.dumps(injected_payload, ensure_ascii=False)}\n\n",
            )
            logger.info(f"已注入运行中用户消息（消息引导）: {inject_text[:80]}")
            return True

        # 上游提前断开（stream_truncated）的重试计数：单次请求内"连续"中断
        # 才累计——每轮正常完成的 API 调用会把计数归零（见下方清零点），
        # 重新发起请求（新轮次/续写重发）后重新计数；连续达到
        # stream_truncated_retries 上限才终止任务（长任务不再被历史累计误杀）
        model_retries = 0
        text_tool_call_retries = 0
        todo_loop_guard = TodoLoopGuard()
        if is_responses:
            from .agent_runtime.responses_context import start_turn
            start_index = next((i for i, m in enumerate(messages) if m is latest_user_message), None)
            tool_request.responses_context = start_turn(messages, start_index=start_index)
            tool_request.responses_context["stop_checker"] = stop_checker
        if permission_resume:
            messages = copy.deepcopy(permission_resume["messages"][:-1])
            current_round_number = permission_resume.get("round", current_round_number)
            if is_responses:
                tool_request.responses_context = permission_resume.get("responses_context") or tool_request.responses_context
                tool_request.responses_context["stop_checker"] = stop_checker
        while not stop_checker():
            task_cost_store.update_round(permission_runtime.id, current_round_number)
            permission_replaying = permission_resume is not None
            stream.set_round_start()
            # 每轮检查点：取出注入消息，本轮模型调用即可看到
            try:
                await _consume_injected_message()
            except Exception as inject_error:
                logger.warning(f"处理注入消息失败（跳过）: {inject_error}")
            if todo_loop_guard.exhausted:
                detail = todo_loop_guard.error_message
                await session_chat_memory.add_chat_history({"role": "assistant", "error": detail})
                await _stream_emit(stream, _sse_error_payload(detail))
                stream.stop_requested = True
                break
            tool_request.tools = todo_loop_guard.filter_tools(round_tools) or None
            todo_context.sync(messages)
            todo_loop_guard.update_context(messages)
            # 思考回传整形只作用于请求副本：运行时 messages 保留每轮模型原始
            # 输出，并按原值落盘。请求副本最多保留最新 assistant 的思考；
            # 最新工具调用本轮缺失时回退最近一次真实思考，旧 assistant 字段剥离。
            # print(f"[DEBUG] messages: {str(messages)}")
            # 调试打印改为单行概要：不再整包 str(messages)（带图轮次会刷出
            # MB 级 base64，且任务循环每轮重复打印同一张图，易误判为重复携带）
            if logger.isEnabledFor(10):
                logger.debug("模型调用消息概要：%s", _messages_debug_summary(messages))
            # 大上下文下整包转储会向控制台刷 MB 级文本并拖慢循环，只打印概要
            # print(f"[DEBUG] 本轮模型调用：消息 {len(messages)} 条")
            full_response = ""
            full_reasoning = ""
            provider_state = None
            finish_reason = None  # 追踪模型完成原因：stop（正常完成）、length（token 截断）、tool_calls（工具调用）
            pending_finish_payload: dict[str, Any] | None = None  # 延后发送 finish_reason，先发 usage 尾帧
            stream_error = None  # 追踪上游流式错误（与用户手动停止区分，避免误记为"停止任务"）
            stream_truncated = False  # 本轮流被上游提前关闭（EOF 未收到 finish_reason）
            tool_calls: List[dict] = []
            text_tool_call_buffer = TextToolCallBuffer()
            usage_accumulator = UsageAccumulator()
            # 将整形后的请求副本附加到 tool_request；运行时 messages 保持原样。
            tool_request.messages = build_request_messages(_copy_for_request(messages, api_type if api_type in {"messages", "responses"} else None))
            # 临时核对上游实际 assistant 消息时启用：
            # log_upstream_assistant_messages(
            #     ChatLLM._serialize_messages(tool_request.messages),
            #     source="main",
            # )
            # 工具调用流式阶段无输出超时（0=不限制）：部分服务商在 SSE 输出
            # tool_calls 期间会无限卡住（连接不断、永无后续事件），HTTP 读
            # 超时（默认 1800s）既兜不住也不该终止任务。首个 tool_calls
            # 增量到达后开始按"事件间隔"计时（期间任意后续事件都会续期，
            # finish_reason 到达后停止计时）；超时只放弃本次工具调用（以
            # 失败结果反馈模型并继续运行），不终止任务。
            tool_call_stream_timeout = _load_tool_call_stream_timeout()
            tool_phase_deadline: float | None = None
            tool_phase_timeout_hit = False
            # 上游提前断开标记（EOF 且未收到 finish_reason，由 ChatLLM 补发标记帧）：
            # 此前该场景与正常收尾走同一路径——空正文静默落盘并结束任务，思考
            # 内容全部丢失；现改为截断续写重试：先落盘已生成的部分内容，再以
            # 内部消息提示模型继续（同 finish_reason=length 语义）。零或负数
            # =不限制（一直重试到 max_model_retries，兜底任务不中断）。
            stream_truncated = False
            try:
                stream_truncated_retries = int(load_var("STREAM_TRUNCATION_MAX_RETRIES", 5))
            except (TypeError, ValueError):
                stream_truncated_retries = 2
            if stream_truncated_retries <= 0:
                stream_truncated_retries = None
            # 手动迭代 async generator（而非 async for）：需要对工具调用阶段
            # 施加"事件间隔"超时；超时/提前退出时显式 aclose 立即断开上游连接
            # print(f"[DEBUG] tool_request: {tool_request}")
            sse_iter = (replay_stream(permission_resume) if permission_replaying else ChatLLM.chat_completions(
                request = tool_request, # 传递完整的 ChatLLMRequest 对象（已包含 messages）
                stream = True,
                model_config = chat_config_effective,
                stop_checker = stop_checker  # 父级停止信号（与 sub_agent 派发共享同一 closure）
            )).__aiter__()
            try:
                while True:
                    if tool_phase_deadline is None or tool_call_stream_timeout <= 0:
                        try:
                            sse_chunk = await sse_iter.__anext__()
                        except StopAsyncIteration:
                            break
                    else:
                        remaining = tool_phase_deadline - time.monotonic()
                        if remaining <= 0:
                            # finish_reason 已到达后的尾部停顿（usage/[DONE]
                            # 尾帧迟到）不算工具调用失败：按正常收尾处理
                            tool_phase_timeout_hit = finish_reason is None
                            break
                        try:
                            sse_chunk = await asyncio.wait_for(
                                sse_iter.__anext__(), timeout=remaining
                            )
                        except asyncio.TimeoutError:
                            tool_phase_timeout_hit = finish_reason is None
                            break
                        except StopAsyncIteration:
                            break
                    # 工具调用阶段收到任意事件都续期（含 usage/finish 等尾帧）
                    if tool_phase_deadline is not None and tool_call_stream_timeout > 0:
                        tool_phase_deadline = time.monotonic() + tool_call_stream_timeout
                    # print(f"sse_chunk: {sse_chunk}")
                    event = _parse_sse_event(sse_chunk)
                    if event is None:
                        await _stream_emit(stream, sse_chunk)
                        continue
                    provider_state = event.pop("provider_state", None) or provider_state
                    response_record = event.pop("response_record", None)
                    if response_record:
                        await session_chat_memory.add_chat_history(response_record)
                    preview = event.pop("tool_call_preview", None)
                    activity = event.pop("upstream_activity", False)
                    if preview and tool_call_stream_timeout > 0:
                        tool_phase_deadline = time.monotonic() + tool_call_stream_timeout
                    if activity and tool_phase_deadline is not None and tool_call_stream_timeout > 0:
                        tool_phase_deadline = time.monotonic() + tool_call_stream_timeout
                    if event.get("context_window_exceeded"):
                        event["error"] = "Messages 模型上下文窗口已用尽，请压缩历史后重试"
                    if event.get("refusal") and not full_response:
                        event["error"] = "Messages 模型拒绝了本次请求"
                    for private_key in ("response_complete", "replay_eligible", "stop_reason", "stop_sequence", "context_window_exceeded", "refusal"):
                        event.pop(private_key, None)
                    if preview or activity:
                        continue
                    if event.get("warning"):
                        await _stream_emit(stream, sse_chunk)
                        continue
                    if event.get("stream_truncated"):
                        # 上游提前断开（EOF 未收到 finish_reason）：内容不完整。
                        # 置标记后跳出，走下方"截断续写重试"路径（先落盘已生成的
                        # 部分内容，再以内部消息提示模型继续），不按正常收尾处理
                        stream_truncated = True
                        break
                    if event.get("done") or stop_checker():
                        if pending_finish_payload is not None:
                            await _stream_emit(stream, f"data: {json.dumps(pending_finish_payload, ensure_ascii=False)}\n\n")
                            pending_finish_payload = None
                        break
                    if event.get("error") is not None:
                        await _stream_emit(stream, f"data: {json.dumps(event, ensure_ascii=False)}\n\n")
                        if event.get("retrying"):
                            if event.get("discard_tool_calls"):
                                tool_calls.clear()
                                finish_reason = None
                                pending_finish_payload = None
                                tool_phase_deadline = None
                            # 网络失败重试帧：ChatLLM 内部正在按配置自动重试，
                            # 只透传给前端提示，不终止任务；连续失败达到重试上限时
                            # 上游会改发 retrying=False 的终止性错误帧。
                            # 重试是瞬态过程（多数情况下下一次就成功），中间失败
                            # 不落盘——只保留前端实时提示；最终失败由下方终止帧
                            # 统一落盘（附带完整重试统计），避免轮次被过程性
                            # 事件塞满。注意此处不能 continue 掉任务状态维护。
                            continue
                        stream_error = event.get("error")
                        stream_error_meta = event if isinstance(event, dict) else {}
                        stream.stop_requested = True
                        break
                    # ChatLLM 做了统一处理，会单独发送 usage 事件（不带 finish_reason / choices）
                    # 只要本事件携带 usage 就尝试收集，后续由 completion_id/指纹去重
                    usage_accumulator.collect(event)
                    # 捕获 finish_reason 信号（stop/length/tool_calls）
                    if event.get("finish_reason") is not None:
                        finish_reason = event["finish_reason"]
                        pending_finish_payload = {"finish_reason": finish_reason}
                        if event.get("id") is not None:
                            pending_finish_payload["id"] = event["id"]
                        if event.get("usage") is not None:
                            pending_finish_payload["usage"] = event["usage"]
                        # 模型输出已结束（后续只剩 usage/[DONE] 尾帧）：保留
                        # 计时但标记 finish 已到达——尾帧若停顿按正常收尾，
                        # 不再判定为工具调用失败（超时分支检查 finish_reason）
                        event = event.copy()
                        event.pop("finish_reason", None)
                    choices = event.get("choices")
                    # 部分服务会在 finish_reason 之后再发一帧 choices:[] + usage 统计帧
                    # 这类帧需要优先透传 usage，然后再发送 finish_reason，避免前端提前收流
                    if isinstance(choices, list) and len(choices) == 0 and event.get("usage") is not None:
                        usage_event = {"type": "usage", "usage": event["usage"]}
                        if event.get("id") is not None:
                            usage_event["id"] = event["id"]
                        await _stream_emit(stream, f"data: {json.dumps(usage_event, ensure_ascii=False)}\n\n")
                        if pending_finish_payload is not None:
                            await _stream_emit(stream, f"data: {json.dumps(pending_finish_payload, ensure_ascii=False)}\n\n")
                            pending_finish_payload = None
                        continue
                    content = event.get("content")
                    reasoning_content = event.get("reasoning_content")
                    tool_calls_delta = event.get("tool_calls")
                    function_call_delta = event.get("function_call")  # 兼容老模型
                    if content:
                        full_response += content
                        visible_content = text_tool_call_buffer.push(content)
                        if visible_content:
                            debug_stream_print(visible_content)
                    else:
                        visible_content = ""
                    if reasoning_content:
                        full_reasoning += reasoning_content
                        debug_stream_print(reasoning_content)
                    # 优先处理 tool_calls，如果为空再处理 function_call（兼容老模型）
                    if tool_calls_delta:
                        _merge_tool_call_delta(tool_calls, tool_calls_delta)
                        if tool_call_stream_timeout > 0:
                            tool_phase_deadline = time.monotonic() + tool_call_stream_timeout
                        # 调试：打印 tool_calls 累积情况
                        # for delta in tool_calls_delta:
                        #     if isinstance(delta, dict):
                        #         idx = delta.get("index", "?")
                        #         func = delta.get("function", {})
                        #         name_part = func.get("name") or ""  # 确保不是 None
                        #         args_part = func.get("arguments") or ""  # 确保不是 None
                        #         if name_part or args_part:
                        #             print(f"[STREAM] tool_call[{idx}] += name:'{name_part[:30]}', args_len:{len(args_part)}", flush=True)
                    elif function_call_delta:
                        # 兼容老模型的 function_call 字段
                        _merge_function_call_delta(tool_calls, function_call_delta)
                        if tool_call_stream_timeout > 0:
                            tool_phase_deadline = time.monotonic() + tool_call_stream_timeout
                        logger.debug(f"function_call_delta: {function_call_delta}")
                        # fc_name = function_call_delta.get("name") or ""
                        # fc_args = function_call_delta.get("arguments") or ""
                        # if fc_name or fc_args:
                        #     print(f"[STREAM] function_call += name:'{fc_name[:30]}', args_len:{len(fc_args)}", flush=True)
                    # 保留工具调用 ID，前端审批与结果必须复用原工具块。
                    filtered_event = _filter_tool_calls_fields(event)
                    if content:
                        if visible_content:
                            filtered_event["content"] = visible_content
                        else:
                            filtered_event.pop("content", None)
                    if filtered_event:
                        await _stream_emit(stream, f"data: {json.dumps(filtered_event, ensure_ascii=False)}\n\n")
            finally:
                # 显式关闭上游响应流：超时/提前 break 时立即断开连接，
                # 不让卡死的 SSE 连接残留在后台
                try:
                    await sse_iter.aclose()
                except Exception:
                    pass
            held_content, text_tool_call_name = text_tool_call_buffer.finish()
            if text_tool_call_name:
                full_response = ""  # 即使同时有原生调用，也不把重复正文标记写入历史。
            if held_content:
                await _stream_emit(
                    stream,
                    f"data: {json.dumps({'content': held_content}, ensure_ascii=False)}\n\n",
                )
            if usage_accumulator.count > 0:
                round_usage_total: dict[str, Any] = {}
                usage_accumulator.merge_to(round_usage_total, _merge_usage_values)
                await session_chat_memory.update_current_round_usage(
                    usage_total=round_usage_total,
                    completion_count=usage_accumulator.count,
                )
                pending_round = getattr(getattr(session_chat_memory, "_round_store", None), "pending_round", None)
                cumulative_usage = pending_round.get("usage_total") if isinstance(pending_round, dict) else None
                if isinstance(cumulative_usage, dict) and cumulative_usage:
                    # 每次模型调用结束后下发整轮绝对值。附接时事件环形缓冲可能
                    # 已裁掉早期 completion 的 usage，不能只靠前端重算回放帧。
                    stream.live_round_usage_total = copy.deepcopy(cumulative_usage)
                    await _stream_emit(
                        stream,
                        f"data: {json.dumps({'round_usage_total': cumulative_usage}, ensure_ascii=False)}\n\n",
                    )
            # print(f"[DEBUG] tool_calls: {tool_calls}")
            if pending_finish_payload is not None:
                await _stream_emit(stream, f"data: {json.dumps(pending_finish_payload, ensure_ascii=False)}\n\n")
                pending_finish_payload = None
            # 连续中断计数复位点：本轮 API 调用正常完成（收到 finish_reason
            # 或 done，未发生截断/错误）——计数归零。此后重新发起的请求
            # （工具调用续轮、length 续写、截断续写）都从中断 0 次重新计数，
            # 即"单次发起请求连续 N 次上游中断才终止任务"
            if not stream_truncated:
                model_retries = 0
            # 上游模型流出错（如连接被切断/重试达到上限）：记录真实错误原因，
            # 而不是伪装成"用户停止任务"。中间重试过程不落盘（仅前端提示），
            # 这里是唯一落盘点：附带完整重试统计，追溯信息不丢。
            if stream_error is not None:
                logger.error(f"模型流式响应出错: {stream_error}")
                # 记录 ai 已生成的内容
                if full_reasoning:
                    await session_chat_memory.add_chat_history({"role": "assistant", "reasoning_content": full_reasoning})
                if full_response:
                    await session_chat_memory.add_chat_history({"role": "assistant", "content": full_response})
                # 记录真实错误，便于事后追溯；附带重试统计（本次流内的失败次数
                # 与重试上限），重试过程本身不落盘、由该终止记录统一呈现
                error_record: dict[str, Any] = {"role": "assistant", "error": str(stream_error)}
                final_retry_count = stream_error_meta.get("retry")
                final_max_attempts = stream_error_meta.get("max_attempts")
                if final_retry_count is not None:
                    error_record["retry"] = final_retry_count
                if final_max_attempts is not None:
                    error_record["max_attempts"] = final_max_attempts
                if stream_error_meta.get("step"):
                    error_record["step"] = stream_error_meta.get("step")
                if stream_error_meta.get("error_detail"):
                    error_record["error_detail"] = stream_error_meta.get("error_detail")
                await session_chat_memory.add_chat_history(error_record)
                break  # 任务因错误结束，退出循环
            # 模型回复过程中用户手动停止任务
            if stop_checker():
                logger.info("停止任务")
                # 记录 ai 生成的内容
                if full_reasoning:
                    await session_chat_memory.add_chat_history({"role": "assistant", "reasoning_content": full_reasoning})
                if full_response:
                    await session_chat_memory.add_chat_history({"role": "assistant", "content": full_response})
                # 手动停止：不再写入"停止任务"假消息，直接以 stopped 状态收尾当前轮次
                # （ tolerate_revoked：用户停止时主进程已撤销令牌并定稿，这里安静跳过）
                await session_chat_memory.stop_current_round()
                break  # 任务结束，退出循环
            if text_tool_call_name and not tool_calls:
                # 文本里的 XML/JSON 只是正文，不是可执行的 tool_calls。不要把它
                # 当最终答复落盘；给模型一次有界纠错机会，也不要向前端泄露标记。
                text_tool_call_retries += 1
                if text_tool_call_retries > 2:
                    detail = "模型连续输出文本形式的工具调用，无法执行；请重试本次任务。"
                    await session_chat_memory.add_chat_history({"role": "assistant", "error": detail})
                    await _stream_emit(stream, _sse_error_payload(detail))
                    stream.stop_requested = True
                    break
                reminder = text_tool_call_reminder(text_tool_call_name)
                messages.append({"role": "user", "content": reminder, "_internal": True})
                await _stream_emit(stream, f"data: {json.dumps({'warning': {'code': 'TEXT_TOOL_CALL_RETRY', 'message': '模型输出了无法执行的文本工具调用，正在要求其改为正常答复。'}}, ensure_ascii=False)}\n\n")
                continue
            if not text_tool_call_name or tool_calls:
                text_tool_call_retries = 0
            known_tool_names = list(round_tool_servers.keys())
            # 归一化工具调用，修复流式拼接异常（函数名/参数被连在一起）
            tool_calls = tool_calls if is_messages or is_responses else normalize_tool_calls(tool_calls, known_tool_names)
            todo_blocked = todo_loop_guard.observe([
                tc.get("function", {}).get("name", "") for tc in tool_calls
            ])
            # 工具调用流式阶段超时且没积累出任何可用调用（首个增量都没有，
            # 或者调用结构损坏被归一化丢弃）：不终止任务，以内部消息提示
            # 模型重新发起工具调用（内部消息不落盘，与截断续写路径一致）
            if tool_phase_timeout_hit and not tool_calls:
                timeout_notice = (
                    f"刚才的工具调用因上游服务在工具调用阶段超过 "
                    f"{int(tool_call_stream_timeout)} 秒无输出而失败（接口卡死，"
                    "参数可能不完整），本次调用已放弃。请重新发起工具调用或继续回答。"
                )
                logger.warning(f"工具调用流式阶段超时（未收到完整调用），提示模型重试")
                messages.append({"role": "user", "content": timeout_notice, "_internal": True})
                await _stream_emit(stream, f"data: {json.dumps({'warning': {'code': 'TOOL_CALL_STREAM_TIMEOUT', 'message': timeout_notice}}, ensure_ascii=False)}\n\n")
                continue
            # 原生文档是按需的一次性输入：收到完整模型响应后立即把此前注入的
            # 文件部件改为文件引用占位，后续请求需再次调用 read_document 才发送。
            # 截断、length 续写和工具流超时都保留原部件，供重试请求继续读取。
            if (
                not stream_truncated
                and finish_reason != "length"
                and not tool_phase_timeout_hit
            ):
                retire_native_document_parts(messages)
            # 检查 tool_calls 是否为空
            if not tool_calls:
                # 上游提前断开（EOF 且未收到 finish_reason）：与 token 截断同语义。
                # 此前该场景与正常收尾不可区分——空正文静默落盘并结束任务，
                # 思考内容看似保留实则回答丢失；现改为截断续写重试。
                if stream_truncated:
                    if stream_truncated_retries > 0 and stream_truncated_retries is not None and model_retries >= stream_truncated_retries:
                        # 重试超限：落盘已生成的思考/正文 + 带重试统计的错误记录，
                        # 结束任务（错误不静默，用户可看到失败原因并重发）
                        logger.warning(f"上游连接提前断开，单次请求内连续重试 {model_retries} 次仍截断，结束任务")
                        if full_reasoning:
                            await session_chat_memory.add_chat_history({"role": "assistant", "reasoning_content": full_reasoning})
                        if full_response:
                            await session_chat_memory.add_chat_history({"role": "assistant", "content": full_response})
                        error_record: dict[str, Any] = {
                            "role": "assistant",
                            "error": (
                                "上游连接在响应完成前断开（未收到 finish_reason），"
                                f"单次请求内连续自动重试 {model_retries} 次仍不完整；已生成的部分内容已保留"
                            ),
                            "step": "read_sse_stream",
                            "retry": model_retries,
                            "max_attempts": stream_truncated_retries,
                        }
                        await session_chat_memory.add_chat_history(error_record)
                        stream.stop_requested = True
                        break
                    model_retries += 1
                    logger.warning(f"上游连接提前断开（未收到 finish_reason），截断续写重试 #{model_retries}")
                    # 已生成的部分内容进入 messages（模型续写时可见上下文），
                    # 不落盘——避免 JSONL 留下"腰斩的回答"，最终完整回答统一落盘
                    partial_message = {"role": "assistant"}
                    if full_response:
                        partial_message["content"] = full_response
                    if full_reasoning:
                        partial_message["reasoning_content"] = full_reasoning
                    if len(partial_message) > 1:
                        messages.append(partial_message)
                    messages.append({
                        "role": "user",
                        "content": (
                            "上一次回复因连接中断被截断，你已输出的内容可能不完整。"
                            "请从中断处继续完成回答（如结论已完整，请重述一次完整结论）。"
                        ),
                        "_internal": True,
                    })
                    await _stream_emit(stream, f"data: {json.dumps({'warning': {'code': 'STREAM_TRUNCATED_RETRY', 'message': f'上游连接中断，正在自动续写重试（第 {model_retries} 次）'}}, ensure_ascii=False)}\n\n")
                    continue
                # 如果 finish_reason 是 "length"，说明模型输出因 max_tokens 不足被截断
                # 需要提示模型继续完成回答，而不是按"未调用工具"的逻辑处理
                if finish_reason == "length":
                    logger.warning(f"模型输出被截断(finish_reason=length)，提示模型继续完成回答")
                    assistant_message = {"role": "assistant"}
                    if full_response:
                        assistant_message["content"] = full_response
                    if full_reasoning:
                        assistant_message["reasoning_content"] = full_reasoning
                    if len(assistant_message) > 1:
                        messages.append(assistant_message)
                    messages.append({"role": "user", "content": "你的回答因为长度限制被截断了，请继续。", "_internal": True})
                    continue  # 让模型继续，不进入"未调用工具"的逻辑
                assistant_message = {"role": "assistant", "content": full_response} if full_response else None
                if assistant_message is None and full_reasoning:
                    assistant_message = {"role": "assistant", "content": ""}
                if assistant_message is not None:
                    if provider_state:
                        assistant_message["provider_state"] = provider_state
                    # 思考模型的最终回答同样落盘思考过程（SSE 已实时展示，
                    # JSONL 缺失会导致历史回放/审计看不到思考）。落盘永远
                    # 保存模型原始思考全文，不按回传长度裁剪——裁剪只是
                    # "回传"语义，由请求副本（_copy_for_request）承担。
                    # 历史回放不重发 reasoning，无上游 400 风险。
                    if full_reasoning:
                        assistant_message["reasoning_content"] = full_reasoning
                    messages.append(assistant_message)
                    await session_chat_memory.add_chat_history(assistant_message)
                # 任务收尾检查点：注入队列还有待处理消息时不结束任务，
                # 以该消息立即开启下一轮模型调用（当前 SSE 已结束、下次
                # 请求发起前生效，避免注入消息要等任务全部完成后才发起）
                try:
                    if await _consume_injected_message():
                        logger.info("注入消息接管任务收尾：继续下一轮模型调用")
                        continue
                except Exception as inject_error:
                    logger.warning(f"处理注入消息失败（按任务结束处理）: {inject_error}")
                stream.stop_requested = True
                logger.info("本轮对话未返回工具调用，任务结束")
                break
            # 构建包含 tool_calls 的 assistant 消息（符合 OpenAI API 规范）
            assistant_message = {"role": "assistant"}
            if provider_state:
                assistant_message["provider_state"] = provider_state
            if full_response:
                assistant_message["content"] = full_response
            # 带 tool_calls 的 assistant 消息只记录本轮模型实际输出的思考；
            # 历史思考回退、长度裁剪与最新轮占位由请求副本负责，不污染落盘。
            if full_reasoning:
                assistant_message["reasoning_content"] = full_reasoning
            formatted_tool_calls = []
            for tc in tool_calls:
                function_info = tc.get("function") or {}
                tool_name = function_info.get("name")
                if not tool_name:
                    # 结构损坏（连函数名都没有）：无法形成有意义的调用与
                    # 结果配对，跳过（下方 prepare 也会跳过它，不产生孤儿）
                    continue
                # 未知/未授权工具同样保留在 assistant.tool_calls 里：上游对
                # 「assistant 声明的每个 tool_call_id 必须有配对的 tool 结果
                # 消息」做严格校验——若这里剔除而下方 blocked_tools 又为它
                # 生成 tool 结果，会形成"结果无声明"的孤儿 → 上游 400 断流、
                # 任务直接终止（用户切换工具后模型模仿历史调用旧工具时必现）。
                # 保留声明 + 下方统一拦截反馈，模型能自我纠正，任务继续。
                formatted_tc = {
                    "id": tc.get("id", ""),
                    "type": tc.get("type", "function"),
                    "function": {
                        "name": function_info.get("name", ""),
                        "arguments": function_info.get("arguments", "{}")
                    }
                }
                formatted_tool_calls.append(formatted_tc)
            if provider_state:
                for native_call in formatted_tool_calls:
                    native_store.tool_started(session_id, provider_state, native_call["id"])
            # 工具调用流式阶段超时（调用结构已完整/部分可用）：不执行工具，
            # 把本次调用按失败处理反馈模型并继续运行——assistant（tool_calls）
            # 消息与每个工具结果成对落盘，保持工具调用链契约完整，模型可
            # 基于失败结果重试或继续回答
            if tool_phase_timeout_hit:
                timeout_message = (
                    f"工具调用失败：模型服务在输出工具调用的过程中超过 "
                    f"{int(tool_call_stream_timeout)} 秒无任何响应（上游接口疑似卡死），"
                    "本次调用已被中止，参数可能不完整，请重新发起工具调用。"
                )
                logger.warning(f"工具调用流式阶段超时：放弃 {len(formatted_tool_calls)} 个调用，反馈模型继续")
                if formatted_tool_calls:
                    assistant_message["tool_calls"] = formatted_tool_calls
                    messages.append(assistant_message)
                    await session_chat_memory.add_chat_history(assistant_message)
                    for formatted_tc in formatted_tool_calls:
                        timeout_tool_name = formatted_tc["function"]["name"]
                        timeout_call_id = formatted_tc["id"]
                        timeout_arguments = formatted_tc["function"]["arguments"]
                        await session_chat_memory.add_chat_history({
                            "role": "tool",
                            "tool_call_id": timeout_call_id,
                            "tool_name": timeout_tool_name,
                            "arguments": timeout_arguments,
                            "result": timeout_message,
                        })
                        messages.append({
                            "role": "tool",
                            "tool_call_id": timeout_call_id,
                            "content": timeout_message,
                            "_tool_name": timeout_tool_name,
                        })
                        await _stream_emit(stream, f"data: {json.dumps({'tool_return': {'function_name': timeout_tool_name, 'tool_call_id': timeout_call_id, 'arguments': timeout_arguments, 'result': timeout_message, 'timeout': True}}, ensure_ascii=False)}\n\n")
                else:
                    # 部分调用连工具名都不完整：不写空 tool_calls 的 assistant
                    # 消息（回传上游会 400），改用内部消息提示模型重试
                    messages.append({"role": "user", "content": timeout_message, "_internal": True})
                await _stream_emit(stream, f"data: {json.dumps({'warning': {'code': 'TOOL_CALL_STREAM_TIMEOUT', 'message': timeout_message}}, ensure_ascii=False)}\n\n")
                continue
            if not formatted_tool_calls:
                # 极端防御：本轮所有调用连函数名都无法解析（全部损坏），
                # 不写带空 tool_calls 的 assistant 消息（回传上游会 400），
                # 以内部消息提示模型重新发起或直接回答，任务继续不终止
                broken_notice = (
                    "刚才的工具调用格式损坏（未能解析出函数名），本次调用已放弃。"
                    "请重新发起工具调用，或直接回答用户。"
                )
                logger.warning("工具调用全部损坏（无函数名），提示模型重试")
                messages.append({"role": "user", "content": broken_notice, "_internal": True})
                await _stream_emit(stream, f"data: {json.dumps({'warning': {'code': 'TOOL_CALL_BROKEN', 'message': broken_notice}}, ensure_ascii=False)}\n\n")
                continue
            assistant_message["tool_calls"] = formatted_tool_calls
            messages.append(assistant_message)
            if not permission_replaying:
                await session_chat_memory.add_chat_history(assistant_message)
            permission_resume = None
            # 验证 tool_calls 的完整性
            # print(f"\n[DEBUG] 接收到 {len(tool_calls)} 个工具调用")
            # for i, tc in enumerate(tool_calls):
            #     func_info = tc.get("function", {})
            #     tool_name = func_info.get("name", "unknown")
            #     arguments_str = func_info.get("arguments", "")
            #     print(f"  [{i}] 工具名: {tool_name}")
            #     print(f"      参数字符串长度: {len(arguments_str)}")
            #     # 尝试验证 JSON 是否完整
            #     if arguments_str:
            #         try:
            #             parsed_args = json.loads(arguments_str)
            #             print(f"      ✅ 参数JSON格式正确，键: {list(parsed_args.keys())}")
            #         except json.JSONDecodeError as e:
            #             print(f"      ❌ 参数JSON不完整或格式错误: {e}")
            #             print(f"      参数字符串预览: {arguments_str[:200]}...")
            plan = prepare_tool_execution(tool_calls, known_tool_names)
            parsed_tools = plan.parsed_tools
            if plan.has_parse_error:
                logger.warning("检测到工具参数解析错误，可能导致工具执行失败")
            # over_task 结束信号的配对结果：声明（assistant_message）已在上方
            # 落盘，无论本轮是否还有其他工具调用，都必须生成配对 tool 结果——
            # 否则历史里留下"声明无结果"的悬空 tool_call，下一轮回放发上游时
            # 校验失败（400 空响应体）。生成与收尾判定分离：仅当没有其他可执行
            # 工具时才按原语义收尾（见下方两处 not parsed_tools 分支）。
            if plan.over_task_call:
                _, ot_tc, _, _ = plan.over_task_call
                ot_id = ot_tc.get("id", "") if isinstance(ot_tc, dict) else ""
                ot_ret = "任务已由模型宣布结束（over_task）。"
                native_store.tool_completed(session_id, provider_state, ot_id, ot_ret)
                await session_chat_memory.add_chat_history({
                    "role": "tool",
                    "tool_call_id": ot_id,
                    "tool_name": "over_task",
                    "arguments": "{}",
                    "result": ot_ret,
                })
                messages.append({
                    "role": "tool",
                    "tool_call_id": ot_id,
                    "content": ot_ret,
                    "_tool_name": "over_task",
                })
            blocked_tools = [item for item in parsed_tools if item[2] not in round_tool_servers]
            parsed_tools = [item for item in parsed_tools if item[2] in round_tool_servers]
            if blocked_tools:
                logger.warning(f"检测到 {len(blocked_tools)} 个未授权工具调用，已拦截")
                for _, blocked_tool_call, blocked_tool_name, blocked_tool_args in blocked_tools:
                    blocked_tool_call_id = blocked_tool_call.get("id", "") if isinstance(blocked_tool_call, dict) else ""
                    blocked_ret = (
                        f"工具 {blocked_tool_name} 不在本轮可用工具列表中"
                        "（可能不存在，或已被用户取消选择），本次调用未执行。"
                        "请改用本轮可用的工具完成任务，或直接向用户说明该工具当前不可用。"
                    )
                    await session_chat_memory.add_chat_history(
                        input_text={
                            "role": "tool",
                            "tool_call_id": blocked_tool_call_id,
                            "tool_is_error": True,
                            "tool_name": blocked_tool_name,
                            "arguments": json.dumps(blocked_tool_args, ensure_ascii=False),
                            "result": blocked_ret,
                        }
                    )
                    blocked_tool_message = {
                        "role": "tool",
                        "tool_call_id": blocked_tool_call_id,
                        "tool_is_error": True,
                        "content": blocked_ret,
                        "_tool_name": blocked_tool_name,
                    }
                    messages.append(blocked_tool_message)
                    native_store.tool_completed(session_id, provider_state, blocked_tool_call_id, blocked_ret, True)
                    blocked_event = {
                        "tool_return": {
                            "function_name": blocked_tool_name,
                            "tool_call_id": blocked_tool_call_id,
                            "arguments": blocked_tool_args,
                            "result": blocked_ret,
                            "blocked": True,
                        }
                    }
                    await _stream_emit(stream, f"data: {json.dumps(blocked_event, ensure_ascii=False)}\n\n")
                if not parsed_tools:
                    continue
            if not parsed_tools and not round_tool_servers:
                # over_task 结束信号：配对结果已在上方统一生成（含与其它
                # 工具并发调用的场景），此处按原语义以普通回答收尾
                assistant_message = {"role": "assistant", "content": full_response} if full_response else None
                if assistant_message is not None:
                    messages.append(assistant_message)
                    await session_chat_memory.add_chat_history(assistant_message)
                stream.stop_requested = True
                break
            # 如果没有任何有效工具可执行，退出
            if not parsed_tools:
                # over_task 结束信号：配对结果已在上方统一生成；此处直接退出
                logger.warning("没有可执行的有效工具，退出循环")
                break
            logger.info(f"准备执行 {len(parsed_tools)} 个工具")
            permission_runtime.save("main", {
                "messages": messages, "assistant": assistant_message,
                "pending_round": session_chat_memory._round_store.snapshot_pending_round() if hasattr(session_chat_memory, "_round_store") else None,
                "round": current_round_number,
                "responses_context": {k: v for k, v in (tool_request.responses_context or {}).items() if k != "stop_checker"},
                "tool_servers": round_tool_servers,
            })
            if is_responses and provider_state:
                from chat.protocols.responses_store import tool_result as saved_tool_result
                for _, cached_call, _, _ in parsed_tools:
                    cached_result = saved_tool_result(session_id, provider_state, cached_call["id"])
                    if cached_result and not permission_store.execution(permission_runtime.id, "main", cached_call["id"]):
                        permission_store.completed(permission_runtime.id, "main", cached_call["id"], cached_result["content"])
            parsed_tools, permission_results = await permission_runtime.authorize(
                parsed_tools, round_tool_servers, round_tool_original_names,
            )
            # 工具开始执行事件：参数已完整、即将调用。前端据此把对应工具块
            # 置为"执行中"，等待结果期间有可感知状态。内置工具（write_file/
            # edit_file/read_file/search_files/todo_write 等）与外部 MCP 工具
            # 统一推送；被拦截的未授权工具不推送（它们会立即返回拒绝结果）。
            try:
                for _, start_tc, start_tn, start_ta in parsed_tools:
                    start_event = {
                        "tool_start": {
                            "function_name": start_tn,
                            "arguments": start_ta,
                            # V1 sub_agent：补 tool_call_id（additive），
                            # 前端据此在子任务事件到达前预建独立块；
                            # 旧前端忽略未知字段不受影响
                            "tool_call_id": (
                                start_tc.get("id", "") if isinstance(start_tc, dict) else ""
                            ),
                        }
                    }
                    await _stream_emit(
                        stream,
                        f"data: {json.dumps(start_event, ensure_ascii=False)}\n\n",
                    )
            except Exception as start_emit_error:
                logger.warning(f"tool_start 事件推送失败: {start_emit_error}")
            # 内置工具与 MCP 工具分开执行
            builtin_results = DurableResults(permission_runtime, "main", permission_results)
            external_parsed_tools = []
            sub_agent_calls: list[tuple[int, dict, str, list[dict] | None, str | None, dict | None]] = []
            # 接续去重：同批重复接续同一 agent_id 会读写同一份状态文件，后者直接报错
            # （引导父模型串行调用或改用新实例），避免两个并发任务互相覆盖。
            seen_resume_agent_ids: set[str] = set()
            todo_updated = False
            ask_user_pending = False
            ask_user_questions: list[dict[str, Any]] = []
            # 根据当前消息里仍保留的图片/音频部件去重；已回收的视频区间允许重读。
            # 待注入坐标含引用、质量、视频区间和去重键，注入时现场加载部件。
            read_media_injected_refs = collect_injected_media_keys(limit_media_messages(messages, chat_config_effective)[0])
            read_media_pending_parts: list[tuple[str, Any, Any, Any, str]] = []
            loaded_media_parts = {}
            # read_document 原生分支待注入部件：按目标文件的 supportDocTypes
            # 声明选择；工具结果中的 base64 在下方仅加入下一次模型请求（内存）
            native_doc_pending_parts: list[Any] = []
            native_doc_pending_bytes = 0
            # 同轮并发守卫：供应商单请求最多稳定注入 1 次媒体数据（实证：同一
            # 模型回复并发 2 个 read_media 调用时，多个媒体部件同批注入触发
            # 供应商 400）。本轮解析出的 read_media 调用数 >1 时只执行第 1 个，
            # 其余返回结构化错误占位（不执行、不注入媒体部件），引导模型把
            # 多个来源合并到 references 列表或下一轮再读。
            read_media_calls_total = sum(
                1 for _, _, call_name, _ in parsed_tools if call_name == READ_MEDIA_NAME
            )
            read_media_calls_seen = 0
            document_budget = document_output_token_budget(
                model_config=chat_config_effective, messages=messages, tools=tool_request.tools,
                tool_count=len(parsed_tools))
            for idx, tc, tn, ta in parsed_tools:
                permission_runtime.begin_call("main", tc["id"])
                if is_responses and provider_state:
                    from chat.protocols.responses_store import tool_result
                    cached = tool_result(session_id, provider_state, tc.get("id"))
                    if cached:
                        builtin_results.append({"index": idx, "tool_call": tc, "tool_name": tn,
                                                "tool_args": ta, "result": cached["content"],
                                                "error": "cached_error" if cached.get("is_error") else None})
                        continue
                bounded_args = {**ta, "_max_chars": model_tool_output_char_budget(chat_config_effective),
                                "_max_tokens": document_budget,
                                "_default_shell": resolve_default_command_shell(session_id),
                                "_session_id": session_id,
                                "_round_number": current_round_number}
                if tn == TODO_TOOL_NAME:
                    # 模型自我规划：校验并写入会话 todo（_meta.todo），随后推 SSE 给前端
                    if todo_blocked:
                        todo_result, todo_items = todo_loop_guard.rejection(), None
                    else:
                        todo_result, todo_items = await _apply_session_todo(session_chat_memory, ta)
                    if todo_items is not None:
                        todo_updated = True
                    builtin_results.append({
                        "index": idx,
                        "tool_call": tc,
                        "tool_name": tn,
                        "tool_args": ta,
                        "result": todo_result,
                        "error": None,
                    })
                    continue
                if tn == ASK_USER_TOOL_NAME:
                    # 向用户提问：落一个占位工具结果保持 tool_calls 消息契约完整，
                    # 推 SSE 事件给前端渲染交互卡片；用户回答将作为下一条用户
                    # 消息开启新任务，届时模型基于回答继续
                    questions = normalize_ask_questions(
                        ta.get("questions") if isinstance(ta, dict) else None)
                    if questions is None:
                        ask_result: dict[str, Any] = {
                            "error": "questions 参数无效：需要 1-5 个对象数组，每个对象包含"
                                     "非空 question（≤200 字符）与可选 options（0-6 个非空字符串，每项 ≤100 字符）",
                        }
                    else:
                        ask_result = {
                            "status": "waiting_user",
                            "message": "问题已展示给用户，当前任务已暂停；用户的回答将作为下一条用户消息到达，"
                                       "收到后请基于回答继续任务",
                            "questions": questions,
                        }
                        ask_user_pending = True
                        # 并行多个 ask_user 调用时问题合并推送，不互相覆盖
                        ask_user_questions.extend(questions)
                    builtin_results.append({
                        "index": idx,
                        "tool_call": tc,
                        "tool_name": tn,
                        "tool_args": ta,
                        "result": ask_result,
                        "error": None,
                    })
                    continue
                if tn == READ_MEDIA_NAME:
                    # 同轮并发守卫：只执行本轮第 1 个 read_media 调用；其余
                    # 不执行、不注入媒体部件，返回错误占位引导模型改为把多个
                    # 来源合并进单次调用的 references 列表（或下一轮再读）。
                    # 原因见 read_media_calls_total 初始化处注释。
                    read_media_calls_seen += 1
                    if read_media_calls_seen > 1:
                        duplicate_result: dict[str, Any] = {
                            "ok": False,
                            "error": (
                                f"同一条模型回复里出现了 {read_media_calls_total} 个 read_media 调用，"
                                "本调用是第 "
                                f"{read_media_calls_seen} 个已被跳过：同一轮只允许执行 1 个"
                                " read_media（多个媒体部件并发注入会导致供应商请求报错）。"
                                "请把要读的多个来源合并到一次调用的 references 列表里"
                                "（最多 5 个），或改为分多轮逐个读取。"
                            ),
                            "duplicate_call": True,
                            "read_media_calls_in_round": read_media_calls_total,
                        }
                        builtin_results.append({
                            "index": idx,
                            "tool_call": tc,
                            "tool_name": tn,
                            "tool_args": ta,
                            "result": duplicate_result,
                            "error": None,
                        })
                        continue
                    # 读取当前任务媒体：把 media:// 引用解析为媒体加载坐标
                    #（reference+quality+区间），数据本体（base64）不进入工具结果
                    # 文本（避免刷 JSONL / 超大结果截断），在下方统一处理时按坐标
                    # 现场加载为 user 消息部件（仅内存）
                    read_media_result = await run_sync_tool(execute_read_media,
                        ta,
                        session_id,
                        current_task_media_references,
                        already_injected=read_media_injected_refs,
                        media_limits=get_media_limits(chat_config_effective),
                        vision_enabled=vision_enabled,
                        api_type=api_type if api_type in {"messages", "responses"} else None,
                        loaded_parts=loaded_media_parts,
                    )
                    if read_media_result.get("ok"):
                        read_media_injected_refs.update(
                            read_media_result.get("injected_references") or []
                        )
                        loaded_meta = read_media_result.get("loaded") or []
                        read_media_pending_parts.extend([
                            (
                                item["reference"],
                                item.get("quality"),
                                item.get("start_time"),
                            item.get("end_time"),
                            item["injected_key"],
                            )
                            for item in loaded_meta
                            if item.get("reference")
                        ])
                        # 同一回复只执行一次 read_media，单次至多 5 个来源。
                    builtin_results.append({
                        "index": idx,
                        "tool_call": tc,
                        "tool_name": tn,
                        "tool_args": ta,
                        "result": read_media_result,
                        "error": None,
                    })
                    continue
                if tn == READ_DOCUMENT_NAME:
                    # 按单个文件的 supportDocTypes 决定 auto 模式：命中且原始文件
                    # 可用时只发原生文档；否则返回解析文本。vision 标志不参与此
                    # 分流。模型显式选择 native/text 或区间参数可覆盖 auto。
                    read_document_result = await run_sync_tool(execute_read_document,
                        bounded_args, session_id, support_doc_types=native_doc_types
                    )
                    native_block = read_document_result.get("native") if isinstance(read_document_result, dict) else None
                    if isinstance(native_block, dict) and native_block.get("part") is not None:
                        try:
                            native_size = int(native_block.get("size") or 0)
                        except (TypeError, ValueError):
                            native_size = 0
                        budget_error = native_doc_batch_limit_error(
                            len(native_doc_pending_parts),
                            native_doc_pending_bytes,
                            native_size,
                        )
                        request_mode = str(ta.get("mode") or "auto").strip().lower()
                        is_page_range = "page_start" in ta or "page_count" in ta
                        if budget_error:
                            if request_mode == "native" or is_page_range:
                                read_document_result = {"error": budget_error}
                            else:
                                from factory.table_document import TABLE_EXTENSIONS
                                fallback_mode = ("table" if Path(str(ta.get("filename") or "")).suffix.lower()
                                                 in TABLE_EXTENSIONS else "text")
                                text_args = {**bounded_args, "mode": fallback_mode}
                                read_document_result = await run_sync_tool(execute_read_document,
                                    text_args, session_id, support_doc_types=native_doc_types
                                )
                                if isinstance(read_document_result, dict) and not read_document_result.get("error"):
                                    read_document_result["message"] = (
                                        str(read_document_result.get("message") or "")
                                        + f"；因原生文档批次预算限制，已回退解析文本：{budget_error}"
                                    )
                        else:
                            part = dict(native_block["part"])
                            if is_responses:
                                part["_responses_call_id"] = tc.get("id")
                            native_doc_pending_parts.append(part)
                            native_doc_pending_bytes += native_size
                    builtin_results.append({
                        "index": idx,
                        "tool_call": tc,
                        "tool_name": tn,
                        "tool_args": ta,
                        "result": read_document_result,
                        "error": None,
                    })
                    continue
                if tn == SUB_AGENT_LIST_TOOL_NAME:
                    # 接续发现通道：实时读盘列出可接续的子智能体（不受压缩影响）。
                    # 只读、无参数；子任务白名单不含本工具（子不能再查/接续兄弟）。
                    from factory.agent_runtime.builtin_tools import execute_sub_agent_list
                    try:
                        list_result = await run_sync_tool(execute_sub_agent_list, session_id)
                    except Exception as exc:
                        list_result = {"error": f"列出子智能体失败：{exc}"}
                    builtin_results.append({
                        "index": idx,
                        "tool_call": tc,
                        "tool_name": tn,
                        "tool_args": ta,
                        "result": list_result,
                        "error": None,
                    })
                    continue
                if tn == SUB_AGENT_TOOL_NAME:
                    # 子智能体派发：解析 task/todo/agent_id；真正的执行（并发 gather）
                    # 在下方 external_parsed_tools 阶段统一进行，保证子任务与
                    # MCP 工具同轮并发（builtin_results 只放校验错误占位）。
                    task_text, task_error = normalize_sub_agent_task(
                        ta.get("task") if isinstance(ta, dict) else None)
                    if task_error is not None:
                        builtin_results.append({
                            "index": idx,
                            "tool_call": tc,
                            "tool_name": tn,
                            "tool_args": ta,
                            "result": {"error": task_error},
                            "error": None,
                        })
                        continue
                    initial_todo = None
                    if isinstance(ta, dict) and "todo" in ta:
                        items, _notices, todo_error = normalize_todo_items(
                            ta.get("todo"), prev_items=[])
                        if todo_error is None and items is not None:
                            initial_todo = items
                        elif todo_error:
                            builtin_results.append({"index": idx, "tool_call": tc, "tool_name": tn,
                                                    "tool_args": ta, "result": {"error": todo_error}, "error": None})
                            continue
                    # 接续派发：agent_id 指向历史子智能体（状态在会话侧车）。
                    resume_agent_id: str | None = None
                    resume_state: dict | None = None
                    raw_resume = ta.get("agent_id") if isinstance(ta, dict) else None
                    if raw_resume is not None and str(raw_resume).strip() != "":
                        from memory.sub_agent_store import load_state as load_sub_agent_state
                        from memory.sub_agent_store import normalize_agent_id as normalize_resume_id
                        resume_agent_id, resume_error = normalize_resume_id(raw_resume)
                        if resume_error is not None:
                            builtin_results.append({"index": idx, "tool_call": tc, "tool_name": tn,
                                                    "tool_args": ta, "result": {"error": resume_error}, "error": None})
                            continue
                        if resume_agent_id in seen_resume_agent_ids:
                            builtin_results.append({"index": idx, "tool_call": tc, "tool_name": tn,
                                                    "tool_args": ta, "result": {"error":
                                                        f"同批重复接续子智能体 {resume_agent_id}：请串行调用（等上一个返回后再派下一个），或不传 agent_id 新开实例"},
                                                    "error": None})
                            continue
                        try:
                            resume_state = load_sub_agent_state(session_id, resume_agent_id)
                        except ValueError as exc:
                            builtin_results.append({"index": idx, "tool_call": tc, "tool_name": tn,
                                                    "tool_args": ta, "result": {"error": str(exc)}, "error": None})
                            continue
                        if resume_state is None:
                            builtin_results.append({"index": idx, "tool_call": tc, "tool_name": tn,
                                                    "tool_args": ta, "result": {"error":
                                                        f"子智能体 {resume_agent_id} 没有可接续的状态（可能已被删除轮次回滚清理，或会话来自分享导入——导入包不含接续状态），请不传 agent_id 重新派发"},
                                                    "error": None})
                            continue
                        seen_resume_agent_ids.add(resume_agent_id)
                    sub_agent_calls.append((idx, tc, task_text, initial_todo, resume_agent_id, resume_state))
                    continue
                # 内置文件编辑工具（write_file/edit_file）：服务端本地执行，
                # 结构化结果（path/replacements 等）为后续文件 diff 预留
                file_tool_result = await run_sync_tool(try_execute_builtin_file_tool, tn, bounded_args)
                if file_tool_result is not None:
                    builtin_results.append({
                        "index": idx,
                        "tool_call": tc,
                        "tool_name": tn,
                        "tool_args": ta,
                        "result": file_tool_result,
                        "error": None,
                    })
                    continue
                # 内置终端命令工具（run_command）：服务端本地执行；命令为同步
                # 阻塞调用（可能长达分钟级），经 asyncio.to_thread 放到工作线程
                # 执行，避免卡死事件循环（与 MCP 工具走线程池的语义一致）
                if tn in COMMAND_TOOL_NAMES:
                    command_result = await run_sync_tool(
                        try_execute_builtin_command_tool, tn, bounded_args)
                    builtin_results.append({
                        "index": idx,
                        "tool_call": tc,
                        "tool_name": tn,
                        "tool_args": ta,
                        "result": command_result,
                        "error": None,
                    })
                    continue
                external_parsed_tools.append((idx, tc, tn, ta))
            tool_results = []
            # 使用线程池并发执行 MCP 工具。
            # execute_tool_round 是同步阻塞函数（内部 ThreadPoolExecutor +
            # future.result 等待），必须放到工作线程执行：直接在事件循环里
            # 调用会冻结整个服务（工具卡住时 token_stats/stop_chat 等所有
            # 请求无响应），手动停止也无法生效。
            if external_parsed_tools:
                max_workers = min(int(load_var(
                    "ONE_TASK_MAX_WORKERS", 3)),
                    len(external_parsed_tools))  # 默认最多 3 个线程
                tool_results.extend(await asyncio.to_thread(
                    execute_tool_round,
                    parsed_tools=external_parsed_tools,
                    tool_mcp_servers=round_tool_servers,
                    max_workers=max_workers,
                    tool_original_names=round_tool_original_names,
                ))
            # sub_agent 子任务并发执行：与上面 MCP 线程池调用串行开始（to_thread
            # 已让出事件循环），但子任务之间 gather 并发；信号量限流在
            # run_sub_agent_batch 内部。子任务事件经 emit 回调写入 JSONL 并推 SSE。
            if sub_agent_calls:
                sub_contexts = _build_sub_agent_contexts(
                    sub_agent_calls,
                    round_tools=round_tools,
                    round_tool_servers=round_tool_servers,
                    round_tool_original_names=round_tool_original_names,
                    session_id=session_id,
                    session_chat_memory=session_chat_memory,
                    stream=stream,
                    stop_checker=stop_checker,
                    parent_vision_enabled=vision_enabled,
                    parent_round_number=current_round_number,
                    reply_token_budget=max(128, document_budget),
                )
                tool_results.extend(await run_sub_agent_batch(sub_contexts))
            if builtin_results:
                tool_results.extend(builtin_results)
            if todo_updated:
                try:
                    todos = await session_chat_memory.get_session_todo()
                    await _stream_emit(
                        stream,
                        f"data: {json.dumps({'event': 'todo', 'todos': todos}, ensure_ascii=False)}\n\n",
                    )
                except Exception as todo_emit_error:
                    logger.warning(f"todo 事件推送失败: {todo_emit_error}")
            if tool_results:
                logger.info(f"有 {len(tool_results)} 个工具执行完成")
                # 按索引排序结果
                tool_results.sort(key=lambda x: x['index'])
                oversized_abort = False
                # 统一添加所有工具结果到 messages 和历史记录（使用 session_id 隔离）
                # 获取当前会话的记忆管理器
                for tool_result in tool_results:
                    tool_call = tool_result['tool_call']
                    tool_call_id = tool_call.get("id", "")
                    tool_name = tool_result['tool_name']
                    tool_args = tool_result['tool_args']
                    # _file_diff（内置文件工具的展示用 diff）不进模型上下文：
                    # _format_tool_result 已统一剥离，仅 JSONL 落盘与 SSE 事件中附带
                    raw_result = tool_result['result']
                    if tool_result.get("_permission_cached") and isinstance(raw_result, dict):
                        if tool_name == READ_MEDIA_NAME and raw_result.get("ok"):
                            loaded = raw_result.get("loaded") or []
                            read_media_pending_parts.extend((item["reference"], item.get("quality"), item.get("start_time"), item.get("end_time"), item["injected_key"]) for item in loaded if item.get("reference"))
                            read_media_injected_refs.update(raw_result.get("injected_references") or [])
                        if tool_name == READ_DOCUMENT_NAME and isinstance(raw_result.get("native"), dict) and raw_result["native"].get("part"):
                            native_doc_pending_parts.append(raw_result["native"]["part"])
                        if tool_name == TODO_TOOL_NAME and isinstance(raw_result.get("todos"), list):
                            await session_chat_memory.update_todos(raw_result["todos"])
                    # V2 版本链：摘取 _file_history 入链数据（写前/写后全文）落链，
                    # 失败静默（前端展示仍有 file_diff 兜底）；round 号为当前进行中的轮次号
                    if isinstance(raw_result, dict) and "_file_history" in raw_result and not tool_result.get("_permission_cached"):
                        await _record_file_history(
                            session_id, tool_name, raw_result, current_round_number
                        )
                    permission_runtime.finish_call("main", tool_call_id, raw_result)
                    ret = _format_tool_result(raw_result)
                    file_diff = raw_result.get("_file_diff") if isinstance(raw_result, dict) else None
                    # 终端补记信号：run_command/poll/stop 在补记 external 版本后设置
                    # _file_history_resync（已在 _format_tool_result 中剥离，不进模型上下文）；
                    # 映射为 SSE 顶级标记，前端据此刷新文件徽标/轮次改动按钮——否则
                    # 终端改动的文件链更新了，前端却要等切会话/聚焦才显示。
                    _resync = raw_result.get("_file_history_resync") if isinstance(raw_result, dict) else None
                    file_history_touched = bool(
                        isinstance(_resync, dict) and (_resync.get("recorded") or 0) > 0
                    )
                    # 超大结果拒绝：超过阈值时结果不进入模型上下文，
                    # 改为写入"输出过长"反馈让模型重新考虑工具使用；
                    # 原始结果只保留截断预览到 JSONL，连续超长达到上限后终止任务
                    if oversized_result_threshold > 0 and estimate_text_tokens(ret) > oversized_result_threshold:
                        consecutive_oversized_count += 1
                        estimated_tokens = estimate_text_tokens(ret)
                        oversized_feedback = build_oversized_tool_feedback(
                            tool_name, estimated_tokens, oversized_result_threshold, result_text=ret
                        )
                        logger.warning(f"工具 {tool_name} 返回结果过大"
                            f"（估算 {estimated_tokens} tokens > 拒绝阈值 {oversized_result_threshold}），"
                            f"连续 {consecutive_oversized_count}/{max_oversized_rejections} 次，"
                            "已告知模型重新考虑工具使用")
                        if consecutive_oversized_count >= max_oversized_rejections:
                            # 达到连续拒绝上限：终止任务
                            await session_chat_memory.add_chat_history(
                                {"role": "assistant", "content": oversized_feedback}
                            )
                            await _stream_emit(
                                stream,
                                f"data: {json.dumps({'content': oversized_feedback}, ensure_ascii=False)}\n\n",
                            )
                            stream.stop_requested = True
                            oversized_abort = True
                            break
                        # JSONL 记录：不落完整结果，落截断预览 + 拒绝信息（保留关键头尾）
                        await session_chat_memory.add_chat_history(
                            input_text={
                                "role": "tool",
                                "tool_call_id": tool_call_id,
                                "tool_name": tool_name,
                                "arguments": json.dumps(tool_args, ensure_ascii=False),
                                "result": oversized_feedback,
                                "result_preview": make_oversized_result_preview(ret),
                                "oversized": True,
                                "oversized_estimated_tokens": estimated_tokens,
                            }
                        )
                        # 发送结果到前端 SSE（携带超长标记，前端仍按普通 tool_return 渲染）
                        oversized_event = {
                            "tool_return": {
                                "function_name": tool_name,
                                "tool_call_id": tool_call_id,
                                "arguments": tool_args,
                                "result": oversized_feedback,
                                "oversized": True,
                            }
                        }
                        if file_history_touched:
                            oversized_event["tool_return"]["file_history_touched"] = True
                        await _stream_emit(stream, f"data: {json.dumps(oversized_event, ensure_ascii=False)}\n\n")
                        # 以 tool role 添加超长反馈消息（符合 OpenAI API 规范），模型将看到并重新规划
                        if provider_state:
                            native_store.tool_completed(session_id, provider_state, tool_call_id, oversized_feedback, True)
                        messages.append({
                            "role": "tool",
                            "tool_is_error": True,
                            "tool_call_id": tool_call_id,
                            "content": oversized_feedback,
                            "_tool_name": tool_name,
                            "_oversized": True,
                        })
                        continue
                    # 正常结果：重置连续超长计数，按原逻辑落盘
                    consecutive_oversized_count = 0
                    history_record = {
                        "role": "tool",
                        "tool_call_id": tool_call_id,
                        "tool_name": tool_name,
                        "arguments": json.dumps(tool_args, ensure_ascii=False),
                        "result": ret
                    }
                    history_record["tool_is_error"] = bool(tool_result.get("error") or (isinstance(raw_result, dict) and raw_result.get("error")))
                    if file_diff:
                        # diff 落盘供历史回放渲染（history_parser 已透传该字段）
                        history_record["file_diff"] = file_diff
                    if not any(event.get("role") == "tool" and event.get("tool_call_id") == tool_call_id
                               for event in (getattr(getattr(session_chat_memory, "_round_store", None), "pending_round", None) or {}).get("events", [])):
                        await session_chat_memory.add_chat_history(input_text=history_record)
                    # 发送工具调用结果到前端 SSE
                    tool_ret = {
                        "tool_return": {
                            "function_name": tool_name,
                            "tool_call_id": tool_call_id,
                            "arguments": tool_args,
                            "result": ret
                        }
                    }
                    if file_diff:
                        tool_ret["tool_return"]["file_diff"] = file_diff
                    if file_history_touched:
                        tool_ret["tool_return"]["file_history_touched"] = True
                    if tool_name == SUB_AGENT_TOOL_NAME and isinstance(tool_result.get("_sub_agent"), dict):
                        # 子任务最终回复：前端不渲染为普通工具气泡，
                        # 而是在对应子任务块尾部显示"最终回复已返回父智能体"引用条；
                        # 轨迹数据已由 sub_agent 事件流渲染，这里只带状态聚合
                        tool_ret["tool_return"]["sub_agent"] = tool_result["_sub_agent"]
                    await _stream_emit(stream, f"data: {json.dumps(tool_ret)}\n\n")
                    from util.api_timing import tool_result_emitted
                    tool_result_emitted(tool_request)
                    # 以 tool role 添加工具结果消息（符合 OpenAI API 规范）
                    tool_message = {
                        "role": "tool",
                        "tool_call_id": tool_call_id,
                        "content": ret,
                        "_tool_name": tool_name,
                    }
                    if provider_state:
                        is_error = bool(tool_result.get("error") or (isinstance(raw_result, dict) and raw_result.get("error")))
                        tool_message["tool_is_error"] = is_error
                        history_record["tool_is_error"] = is_error
                        native_store.tool_completed(session_id, provider_state, tool_call_id, ret, is_error)
                    messages.append(tool_message)
                if todo_updated:
                    try:
                        todo_context.sync(messages)
                    except Exception as todo_compact_error:
                        logger.warning(f"todo 上下文归并失败：{todo_compact_error}")
                if ask_user_pending and not oversized_abort:
                    # 推送提问事件：前端渲染问题/选项/自由输入卡片；
                    # 回答作为下一条用户消息发送，与本轮任务解耦
                    try:
                        ask_event = {"event": "ask_user", "questions": ask_user_questions}
                        await _stream_emit(
                            stream,
                            f"data: {json.dumps(ask_event, ensure_ascii=False)}\n\n",
                        )
                    except Exception as ask_emit_error:
                        logger.warning(f"ask_user 事件推送失败: {ask_emit_error}")
                    # 本轮任务到此暂停：占位工具结果已落盘、消息契约完整，
                    # 置任务停止信号后循环正常退出（done 标记 + 收尾压缩）
                    stream.stop_requested = True
                if oversized_abort:
                    break
                # read_media 数据注入：按坐标现场加载媒体 base64 部件，作为 user
                # 消息追加进 messages（仅内存，不落盘历史——media:// 引用已随用户
                # 消息落盘，这里只为让模型看到数据）。占位计费口径已覆盖 user 多模
                # 态部件。加载失败的坐标以占位文本告知模型，避免静默丢失。
                if read_media_pending_parts and not oversized_abort:
                    # 视频一次性消费：注入新片段前，先回收先前注入的 video
                    # 部件（供应商单请求仅 1 个视频；多段切片滞留也会撑爆
                    # token）——占位文本替代数据，工具结果文本不受影响
                    retire_prior_video_parts(messages)
                    loaded_infos = []
                    for reference, quality, start_time, end_time, _key in read_media_pending_parts:
                        info = loaded_media_parts.pop(_key, None)
                        if info is None:
                            info = await run_sync_tool(load_any_media_model_part,
                                session_id, reference, quality=quality,
                                start_time=start_time, end_time=end_time,
                                **({"api_type": api_type} if api_type in {"messages", "responses"} else {}),
                            )
                        loaded_infos.append((_key, reference, info))
                    # 组装（含 caption 配键）与单批视频配额裁剪走共用 helper，
                    # 与子任务注入同口径；retained_keys 与最终部件逐项对齐。
                    media_parts, media_keys = assemble_injected_media_parts(loaded_infos)
                    retained_keys = [
                        key if isinstance(part, dict) and part.get("type") in {"image_url", "input_audio"} else None
                        for key, part in zip(media_keys, media_parts)
                    ]
                    media_message: dict[str, Any] = {
                        "role": "user",
                        "content": [
                            {
                                "type": "text",
                                "text": (
                                    "以下是你刚才调用 read_media 读取的媒体内容"
                                    "（按引用顺序排列）："
                                ),
                            },
                            *media_parts,
                        ],
                        "_internal": True,
                        "_media_injected_keys": retained_keys,
                    }
                    if is_responses:
                        media_message["tool_call_id"] = next((tc.get("id") for _, tc, name, _ in parsed_tools if name == READ_MEDIA_NAME), None)
                    messages.append(media_message)
                    read_media_pending_parts = []
                # read_document 原生文档注入：工具结果中的原生部件作为 user 消息
                # 仅加入下一次请求（不落盘）。注入前回收旧部件为文件占位，避免
                # 多轮累积；原生工具结果不附加解析文本，文本模式由工具单独返回。
                if native_doc_pending_parts and not oversized_abort:
                    retire_native_document_parts(messages)
                    messages.append({
                        "role": "user",
                        "content": [
                            {
                                "type": "text",
                                "text": (
                                    "以下是你刚才调用 read_document 读取的文档内容"
                                    "（原生文档，按文件名顺序排列）："
                                ),
                            },
                            *native_doc_pending_parts,
                        ],
                        "_internal": True,
                    })
                    native_doc_pending_parts = []
                # 任务内上下文预算管理：全量上下文达到单轮阈值（窗口×比例）时，
                # 压缩持久层历史（老轮次→摘要块+最近问题）并重建内存历史部分。
                # 此前历史只在请求开始/收尾时压缩，长任务中会一路膨胀到窗口上限。
                try:
                    task_history_compacted = False
                    rebuilt_messages = await _compact_task_context_if_needed(
                        messages,
                        tool_request,
                        session_chat_memory,
                        stream,
                        threshold=context_compaction_threshold,
                        backend_history_rounds=backend_history_rounds,
                        runtime_sys_text=runtime_sys_text,
                        file_block_text=active_file_block,
                        event_emitter=lambda payload: _emit_compaction_event(stream, session_chat_memory, payload),
                    )
                except asyncio.CancelledError:
                    raise
                except ContextCompactionError as exc:
                    # 严格"失败则停止"：任务内自动压缩的整条重试降级链已耗尽仍失败，
                    # 继续生成只会让上下文持续膨胀、下一批极易超窗（原始问题场景），
                    # 因此与任务前/首调用压缩同策略——终止当前任务。
                    detail = f"任务内历史压缩失败（重试降级链已耗尽），任务已终止：{exc}"
                    logger.error(f"{detail}")
                    stream.stop_requested = True
                    await _stream_emit(stream, _sse_error_payload(detail))
                    return
                except Exception as exc:
                    logger.warning(f"任务内历史压缩跳过：{exc}")
                    rebuilt_messages = None
                if rebuilt_messages is not None:
                    messages = rebuilt_messages
                    if is_responses:
                        from .agent_runtime.responses_context import mark_baseline
                        mark_baseline(tool_request.responses_context, messages)
                    native_store.reset_replay(messages)
                    todo_context = TodoContext(latest_todo_exchanges(messages))
                    task_history_compacted = True
                try:
                    current_tool_result_count = await session_chat_memory.get_current_round_tool_result_count()
                    # 用户目标语义是「历史部分预算」；单轮压缩要与完整请求估算比较，
                    # 用 _compact_task_context_if_needed 换算好的完整请求目标（包含
                    # system/tools/摘要预留/问题索引），两者共享同一预算。
                    round_compaction = await compact_active_round_context_if_needed(
                        messages,
                        tool_request,
                        compression_index=current_tool_result_count,
                        event_emitter=lambda payload: _emit_compaction_event(stream, session_chat_memory, payload),
                        responses_manager=session_chat_memory,
                        # 同一次阈值触发先压历史再压本轮工具轨迹；让两部分共享目标预算。
                        enforce_target=task_history_compacted,
                        full_request_target=_last_task_compaction_target or None,
                    )
                except asyncio.CancelledError:
                    raise
                except ContextCompactionError as exc:
                    # 严格"失败则停止"：单轮压缩重试降级链耗尽后本轮工具轨迹无法
                    # 收缩，下一批工具结果大概率超窗，终止当前任务而不是原样继续。
                    detail = f"单轮工具轨迹压缩失败（重试降级链已耗尽），任务已终止：{exc}"
                    logger.error(f"{detail}")
                    stream.stop_requested = True
                    await _stream_emit(stream, _sse_error_payload(detail))
                    return
                except Exception as exc:
                    logger.warning(f"单轮工具上下文压缩跳过：{exc}")
                    round_compaction = None
                if round_compaction is not None and round_compaction.triggered:
                    messages = round_compaction.messages
                    if is_responses:
                        from .agent_runtime.responses_context import mark_baseline
                        mark_baseline(tool_request.responses_context, messages)
                    native_store.reset_replay(messages)
                    todo_context = TodoContext(latest_todo_exchanges(messages))
                        # 单轮压缩的 start/done 已由 event_emitter 按实际发生顺序
                        # 写入当前 chat_round.events，不再重复保存顶层摘要状态。
        # 写入结束消息到文件
        await session_chat_memory.add_chat_history({"role": "assistant", "done": "[DONE]"})
        permission_final_state = "completed"
        # 收尾压缩（trigger_reason="post"）已移除：任务结束时压缩会把刚完成的
        # 轮次并入摘要，模型下一轮只能看到摘要而非原文，编辑文件等需要精确
        # 内容的操作会因细节丢失而失准。历史统一在"任务开始时（auto）"与
        # "任务内超阈值（task）"两个时机压缩。
    except asyncio.CancelledError:
        # 服务端关停/新消息打断/用户手动停止取消：尽力把已生成内容落盘。
        # 手动停止（stream.user_stop_requested）时以 stopped 状态收尾轮次，
        # 与生成流中的优雅停止路径同构；其余取消保持 interrupted 语义
        # （error 事件落盘，进程重启后同样可恢复）。
        try:
            if getattr(stream, "permission_suspend", False):
                permission_store.set_task_state(permission_runtime.id, "suspended")
            elif getattr(stream, "user_stop_requested", False):
                await session_chat_memory.stop_current_round()
            else:
                await session_chat_memory.add_chat_history({
                    "role": "assistant",
                    "error": "生成任务已取消（新消息打断或服务停止）",
                })
        except Exception:
            pass
        raise
    except Exception as ce:
        # 错误同时写历史与推 SSE：只落盘不推送会让前端在无事件的长连接上无限等待
        try:
            await session_chat_memory.add_chat_history({"role": "assistant", "error": str(ce)})
            await _stream_emit(stream, _sse_error_payload(f"生成任务异常终止: {ce}"))
        except Exception:
            pass
        raise ce
    finally:
        permission_state = permission_store.task(permission_runtime.id)
        if getattr(permission_runtime, "costs", None):
            from memory import task_cost_store
            task_cost_store.finish(permission_runtime.id,
                "suspended" if permission_state and permission_state["state"] == "suspended"
                else "cancelled" if stop_checker() and permission_final_state != "completed" else permission_final_state)
            await permission_runtime.costs.notify()
        permission_runtime.close("suspended" if permission_state and permission_state["state"] == "suspended"
                                 else "cancelled" if getattr(stream, "user_stop_requested", False) or (permission_state and permission_state["state"] == "cancelled") else permission_final_state)
        # 前置压缩/预算检查可能在进入模型循环前直接返回；已接收的提问也必须
        # 收尾，不能留下 writer 仍存活、以后却无法恢复的 running 检查点。
        pending_round = getattr(getattr(session_chat_memory, "_round_store", None), "pending_round", None)
        if pending_round is not None and not (permission_state and permission_state["state"] == "suspended"):
            session_chat_memory._finish_current_round("stopped" if getattr(stream, "user_stop_requested", False) else "error",
                                                      tolerate_revoked=True)
        stream.stop_requested = True
        # target_round / insert_round 兜底复位：正常路径由收尾替换/插入逻辑
        # 复位，异常路径下管理器缓存随 cleanup 销毁自然复位；这里显式兜底防
        # cleanup 失败残留到下一轮
        try:
            session_chat_memory.set_target_round(None)
            session_chat_memory.set_insert_round(None)
        except Exception:
            pass
        await cleanup_chat_memory_manager(session_id)
        await cleanup_file_memory_manager(session_id)
        await stream.finish()


# 生成任务执行模式：process（默认，每会话独立 worker 进程 + os.chdir 会话目录）
# 或 inline（生成循环留在主进程，全局 cwd 语义，供测试与故障兜底）。
# 懒加载 .env 的 CHAT_WORKER_MODE；测试可直接补丁本变量。
_CHAT_WORKER_MODE: str | None = None


def _generation_use_worker() -> bool:
    global _CHAT_WORKER_MODE
    mode = (_CHAT_WORKER_MODE or "").strip().casefold()
    if not mode:
        try:
            mode = str(load_var("CHAT_WORKER_MODE", "process") or "process").strip().casefold()
        except Exception:
            mode = "process"
        _CHAT_WORKER_MODE = mode
    return mode not in {"inline", "main", "off", "false", "0", "no"}


async def _wait_worker_idle(proxy, timeout: float = 15.0,
                            expected_generation: int | None = None) -> bool:
    """等待会话 worker 退出「本次停止所针对的那一轮」生成；超时强制终止兜底。

    JSONL 写入是「临时文件 + 原子替换」，强制终止不会损坏已落盘数据；
    未收尾的当前轮由 worker 重启后的检查点恢复机制标记 interrupted。

    代次校验（关键）：is_generation_running 是共享布尔量，用户“停止后立即重发”
    时新 generate 会把它重新置 True。旧实现据此误判“旧任务仍在跑”，等到超时
    就 terminate，把正在跑新消息的 worker 强杀（新消息被吃）。现在记下进入时
    的代次：一旦发现代次变了，说明本轮已被新生成接管，立即退让不插手——
    新任务由它自己的生命周期负责，旧停止不再有权限定它。

    返回 False 表示等待期间已有新代次接管（调用方必须退让）；True 表示
    本轮已空闲，或同代次卡死后已执行强制回收。
    """
    deadline = time.monotonic() + timeout
    seq_reader = getattr(proxy, "generation_seq", None)
    start_seq = (expected_generation if isinstance(expected_generation, int)
                 else seq_reader() if callable(seq_reader) else None)
    # 后台硬停止可能在新 generate 派发后才被调度。此时 running 属于新
    # 代次，必须立即退让，不能把它当旧代次等待并最终强杀。
    if (callable(seq_reader) and start_seq is not None
            and seq_reader() != start_seq):
        return False
    while proxy.is_generation_running():
        if callable(seq_reader):
            current_seq = seq_reader()
            # 代次变了 = 新 generate 已接管；我等的旧轮已不在等待范围内
            if start_seq is not None and current_seq != start_seq:
                logger.info(
                    "停止等待退让：生成代次 %s → %s（新任务已接管，不强杀 worker）",
                    start_seq, current_seq,
                )
                return False
        if time.monotonic() >= deadline:
            # 终止前二次确认：期间若已换代，仍以“不插手”为准
            if callable(seq_reader) and start_seq is not None and seq_reader() != start_seq:
                logger.info("停止等待超时但代次已变化，跳过强杀")
                return False
            proxy.terminate("等待旧生成任务退出超时")
            return True
        await asyncio.sleep(0.05)
    return True


async def _wait_worker_generation(proxy, stream) -> None:
    """worker 模式下占位 stream.task 的等待任务：worker 报告完成后退出。

    保留 stream.task 的既有语义（可 cancel、done 表示生成结束）。
    worker 进程 spawn + 初始化有秒级延迟，必须先等到 task_started
    （is_generation_running 翻转）再判断结束，否则会把"尚未开始"误判成
    "已完成"，导致流内事件全部丢失。等待 started 不设固定时限：进程
    存活就继续等（重型 MCP 冷启动探测 + 模型长首字延迟可能超过任意
    固定值，误判会直接终止仍在生成的任务）；进程死亡时 reader 线程
    会合成 task_done 收尾，短暂等待其兜底后强制 finish，避免流挂死。
    """
    while not proxy.is_generation_running():
        if stream.done:
            return
        if not proxy.is_alive():
            # 进程已退出：正常情况 reader 已合成 task_done 收尾；短暂等待
            # 兜底后仍未收尾则强制 finish（与旧 60s 超时语义等价但更精准）
            for _ in range(50):
                if stream.done:
                    return
                await asyncio.sleep(0.1)
            break
        await asyncio.sleep(0.05)
    while not stream.done and proxy.is_generation_running():
        await asyncio.sleep(0.1)
    if not stream.done:
        await stream.finish()


async def _retire_interrupted_tasks(session_id: str) -> int:
    """New user input supersedes a dead task, retaining its recoverable history.

    This is a new model turn, not a replay of possibly executed tools. Explicit
    permission-panel resume remains available until the new message is sent.
    """
    from memory import permission_store, task_cost_store
    from factory.agent_runtime.permission_runtime import close_pending_native
    permission_store.pending(session_id)
    with permission_store.database() as db:
        dispatching = db.execute("SELECT 1 FROM tasks t JOIN checkpoints c ON c.task=t.id AND c.agent='main' WHERE t.session=? AND t.state='running' AND COALESCE(json_extract(t.data,'$.preview'),0)=0 LIMIT 1", (session_id,)).fetchone()
        orphan_ids = [row[0] for row in db.execute("SELECT id FROM tasks WHERE session=? AND state='suspended' AND COALESCE(json_extract(data,'$.preview'),0)=0 ORDER BY updated", (session_id,))]
    if dispatching:
        raise ValueError("原任务正在执行或恢复中，请等待完成或停止原任务后再发送")
    if not orphan_ids:
        return 0
    claimed = []
    try:
        for task_id in orphan_ids:
            claimed.append(permission_store.claim_interrupted_task(task_id))
        manager = await get_chat_memory_manager(session_id)
        reason = "原任务因服务中断而结束，已由新消息接续"
        for current in claimed:
            task_id = current["id"]
            snapshot = permission_store.load_checkpoint(task_id) or {}
            original = current["data"].get("request", {})
            await manager.finish_saved_permission_round(snapshot.get("pending_round"),
                original.get("target_round"), original.get("insert_round"),
                status="interrupted", task_id=task_id, reason=reason)
            close_pending_native(task_id, session_id, reason)
            permission_store.set_task_state(task_id, "cancelled")
            task_cost_store.finish(task_id, "cancelled")
        return len(claimed)
    finally:
        for current in claimed:
            permission_store.release_resume(current["id"], current["epoch"])


async def _start_session_generation(proxy, stream, tool_request: ChatLLMRequest, permission_resume_id=None) -> bool:
    """启动一次生成任务。

    worker 模式：把请求序列化派发给会话 worker（懒启动进程），并把等待任务
    挂到 stream.task；inline 模式：保持旧行为，在主进程内起 asyncio 任务。
    返回 False 表示启动失败（已向流内写入 error 事件）。
    """
    session_id = normalize_session_id(getattr(tool_request, "session_id", "default"))
    # 权限恢复的新流只含恢复点之后的事件；检查点里更早的工具结果仍由
    # 历史快照提供，不能声明可替换整个任务。日志本身仍保存全部恢复段。
    stream._replay_has_history_prefix = bool(permission_resume_id)
    resume_claim = None
    if permission_resume_id:
        from memory.permission_store import task
        resume_claim = task(permission_resume_id)
    def release_unadopted_resume():
        if resume_claim:
            from memory.permission_store import release_resume
            try:
                release_resume(permission_resume_id, resume_claim["epoch"])
            except Exception:
                logger.exception("释放未被接管的恢复任务失败")
    if not permission_resume_id:
        try:
            retired = await _retire_interrupted_tasks(session_id) if _request_has_new_user_message(tool_request) else 0
        except Exception as error:
            await _stream_emit(stream, _sse_error_payload(f"无法接续中断任务：{error}"))
            await stream.finish()
            return False
        if retired:
            await _stream_emit(stream, "data: " + json.dumps({"warning": {
                "code":"INTERRUPTED_TASK_CONTINUED", "message":"已保存中断任务的轨迹并开始新一轮；结果未知的工具不会自动重跑，请先核对实际效果。"
            }}, ensure_ascii=False) + "\n\n")
    # 会话配置快照：首次正式开始任务时把当前全局默认（模型/工具/工作目录）
    # 固化为会话独立配置，此后该会话不再跟随全局设置变化（幂等，快照过即跳过）。
    try:
        session_chat_memory = await get_chat_memory_manager(session_id)
        if not permission_resume_id and hasattr(session_chat_memory, "_recover_pending_round_checkpoint"):
            # A cached manager can predate the writer's death, including death
            # before a durable tool checkpoint existed. Recheck before new input.
            # 软停止后的 .pending 仍属于正在后台退出的旧代；此时恢复会抢在
            # 新轮写令牌派发前把旧轮再写一遍。真正的进程死亡恢复没有 revoked
            # 标记，仍按原路径执行。
            from factory.session_worker import _lease_already_revoked
            if not _lease_already_revoked(session_id):
                session_chat_memory._recover_pending_round_checkpoint()
        await session_chat_memory.ensure_session_config_snapshot()
    except Exception as snapshot_error:
        logger.warning(f"会话配置快照失败（不影响本轮对话）: {snapshot_error}")
    if proxy is not None:
        # 新流只接收下一代事件；bind → start 窗口内的旧 task_done 由
        # worker 事件 handler 按此目标代次丢弃。
        stream.worker_generation = proxy.generation_seq() + 1
        proxy.bind_stream(stream)
        # 派发前打戳：本进程先写下本轮 epoch（revoked=0），worker 开跑时收养它。
        # 否则「已派发、worker 尚未进生成循环」的窗口里点停止时无令牌可撤，
        # 旧任务在这段时间写的压缩事件/首轮消息会污染新轮。
        dispatch_lease = None
        try:
            from factory.agent_runtime.round_lease import lease_path_for, stamp_dispatch_lease
            lease_file = getattr(session_chat_memory, "_file_path", None)
            if lease_file is not None:
                dispatch_lease = stamp_dispatch_lease(lease_path_for(lease_file), session_id)
        except Exception as lease_error:  # noqa: BLE001
            logger.warning(f"会话 [{session_id}] 派发打戳失败（worker 将自建令牌）: {lease_error}")
        # Preserve explicit parameter selection across the process boundary.
        # Serializing defaults would turn Chat-only defaults into native opts.
        try:
            started = proxy.start_generation(tool_request.model_dump(exclude_unset=True), permission_resume_id=permission_resume_id, lease=dispatch_lease) if permission_resume_id else proxy.start_generation(tool_request.model_dump(exclude_unset=True), lease=dispatch_lease)
        except Exception as error:
            logger.exception("会话 worker 启动失败")
            await _stream_emit(stream, _sse_error_payload(f"会话 worker 进程启动失败：{error}"))
            await stream.finish()
            return False
        if not started:
            await _stream_emit(
                stream,
                _sse_error_payload("会话 worker 进程启动失败，请查看服务端日志"),
            )
            await stream.finish()
            return False
        async def wait_worker():
            try:
                await _wait_worker_generation(proxy, stream)
            finally:
                release_unadopted_resume()
                await stream.finish()
        stream.task = asyncio.create_task(wait_worker())
        return True
    async def run_inline():
        try:
            await _run_chat_generation(tool_request, stream, permission_resume_id=permission_resume_id)
        except asyncio.CancelledError:
            raise
        except RoundAbandoned as abandoned:
            # 写令牌已被撤销（用户已停止）：旧任务迟到收尾，安静退出。
            # 绝不能当成错误推给用户（用户已经看到“已停止”了）。
            logger.info(f"生成任务写令牌已撤销，安静结束：{abandoned}")
        except Exception as error:
            if not stream.done:
                await _stream_emit(stream, _sse_error_payload(f"生成任务异常终止：{error}"))
            logger.exception("会话生成任务异常终止")
        finally:
            release_unadopted_resume()
            await stream.finish()
    stream.task = asyncio.create_task(run_inline())
    return True


async def resume_permission_task(task_id):
    from memory.permission_store import task, load_checkpoint
    saved = task(task_id)
    checkpoint = load_checkpoint(task_id)
    if not saved or not checkpoint:
        raise ValueError("任务检查点不存在")
    session = saved["session"]
    proxy = get_worker_proxy(session) if _generation_use_worker() else None
    if not proxy and str(Path.cwd().resolve()) != saved["data"]["root"]:
        raise ValueError("原任务工作目录已变化，请恢复该目录后重试")
    old = _get_session_stream(session)
    if old and not old.done:
        raise ValueError("会话已有活动任务，请停止后再恢复")
    if proxy:
        proxy.set_loop(asyncio.get_running_loop())
    stream = _set_session_stream(session)
    request = ChatLLMRequest(**saved["data"]["request"])
    if not await _start_session_generation(proxy, stream, request, permission_resume_id=task_id):
        raise ValueError("无法启动恢复任务")


# 聊天 SSE 心跳间隔（秒）：生成任务长时间无增量输出（模型长思考/慢工具/
# 上游网关缓冲）时连接会静默，nginx 等反向代理默认 60s 无数据即断连，
# 浏览器/中间层也可能把静默连接判死——用户端表现为"任务被错误终止"。
# 每 _SSE_HEARTBEAT_SECONDS 秒发一帧 SSE 注释（": ping"）保活链路；
# 前端 readSseResponse 只解析 "data:" 行，注释帧会被自动忽略。
_SSE_HEARTBEAT_SECONDS = 15.0


_SESSION_START_GUARDS = {}


@asynccontextmanager
async def _session_start_guard(session_id):
    # Serialize only setup/dispatch, not SSE consumption. Readers must not see
    # a half-created stream while recovery awaits history/configuration I/O.
    key = (asyncio.get_running_loop(), session_id)
    entry = _SESSION_START_GUARDS.setdefault(key, [asyncio.Lock(), 0])
    entry[1] += 1
    try:
        async with entry[0]:
            yield
    finally:
        entry[1] -= 1
        if not entry[1]:
            _SESSION_START_GUARDS.pop(key, None)


async def _prepare_chat_stream(tool_request):
    session_id = tool_request.session_id
    if _generation_use_worker():
        # Sweep before looking up the proxy, never evict the one about to run.
        sweep_dead_worker_proxies()
        proxy = get_worker_proxy(session_id)
        proxy.set_loop(asyncio.get_running_loop())
    else:
        proxy = None
    stream = _get_session_stream(session_id)
    task_active = bool(stream and stream.task and not stream.task.done())
    task_active = task_active or bool(proxy and proxy.is_generation_running())
    has_message = _request_has_new_user_message(tool_request)
    if stream is None or stream.done or not task_active:
        if not has_message:
            return None, False
    elif not has_message:
        return stream, False
    else:
        stream.user_stop_requested = False
        if proxy is not None:
            from factory.session_worker import _lease_already_revoked
            if not _lease_already_revoked(session_id):
                proxy.request_stop(reason="interrupt")
                await _wait_worker_idle(proxy)
            else:
                # stop_chat_task 已完成语义停止；不能再次等待正在退出的旧
                # worker，否则“软停止后立即重发”又退化为同步硬停止。
                logger.info(f"会话 [{session_id}] 旧轮已软停止，直接派发新消息")
        else:
            stream.stop_requested = True
            stream.task.cancel()
            try:
                await stream.task
            except asyncio.CancelledError:
                pass
            except Exception as error:
                logger.warning(f"旧生成任务退出异常（已忽略）: {error}")
    stream = _set_session_stream(session_id)
    # 原地重发替换关系随任务记录（主进程请求上下文，无需 worker 同步）：
    # 附接 marker 携带 replaces_round，前端撤掉被替换旧轮。非法值归一为 None。
    try:
        _tr = getattr(tool_request, "target_round", None)
        stream.target_round = int(_tr) if _tr is not None and int(_tr) > 0 else None
    except (TypeError, ValueError):
        stream.target_round = None
    await _start_session_generation(proxy, stream, tool_request)
    # A failed start still owns its error frames and must be consumed by the
    # creating request, even if finish() has already run.
    return stream, True


_REPLAY_GAP_WARNING = 'data: {"warning":{"code":"STREAM_REPLAY_GAP","message":"回放日志不可用，部分早期流事件请在任务结束后重新加载完整历史。"}}\n\n'

# 追赶期单次下发的预算（字符数，CJK 下字节数更大，仅作量级控制）：SSE 允许
# 一个 chunk 含多帧（前端按行解析），把 N 次 ASGI send / 浏览器 reader.read()
# 唤醒降为少数几次。长任务回放此前每帧一次 yield，浏览器每帧一次渲染
# 机会 → 表现为"一点点加载十几秒"。按预算分批而非一次全发：保留批间渲染
# 机会，极长任务不会把主线程堵在一个超长任务里。
_SSE_REPLAY_BATCH_CHARS = 128 * 1024


def _batch_sse_frames(frames):
    """按预算把回放帧拼成少数 chunk（帧内容与顺序零变化）。"""
    out = []
    buf = []
    size = 0
    for frame in frames:
        buf.append(frame)
        size += len(frame)
        if size >= _SSE_REPLAY_BATCH_CHARS:
            out.append("".join(buf))
            buf = []
            size = 0
    if buf:
        out.append("".join(buf))
    return out


def _safe_compact_replay(pending):
    """紧凑待回放帧；紧凑自身异常时回退原字节透传（附接绝不能因此断流）。"""
    if not pending:
        return []
    try:
        from .agent_runtime.stream_replay import compact_replay_chunks
        return compact_replay_chunks(pending)
    except Exception as error:
        logger.warning(f"回放紧凑失败，原样透传 {len(pending)} 帧：{error}")
        return list(pending)


def _drain_compact_replay(stream, seen, replay_offset):
    """排空当前待回放段并紧凑，返回 (下发帧列表, seen, replay_offset)。

    缺口语义与原来一致：遇到 gap 先落定已收集段、补警告帧，再继续收集
    （警告位置仍在所覆盖帧之前）。调用期间新到帧不属本段，由 live 循环接管。
    """
    pending = []
    out = []
    while seen < stream.seq:
        chunk, seen, replay_offset, gap = stream.read_replay(seen, replay_offset)
        if gap:
            out.extend(_safe_compact_replay(pending))
            pending = []
            out.append(_REPLAY_GAP_WARNING)
        pending.append(chunk)
    out.extend(_safe_compact_replay(pending))
    return out, seen, replay_offset


def _build_attach_marker(stream, replay_complete: bool) -> dict:
    """构造附接回放 marker（前端补建本轮提问气泡/回填轮次与计时起点用）。

    轮次开始墙钟独立于轮次号门控下发：注册时已有近似值（任务接受时刻），
    检查点确认/worker 事件到达后为精确值；确认前的附接也能拿到可用起点，
    否则前端计时从附接时刻重计。
    """
    # 附接：先发回放标记，前端据此补建“当前轮提问”气泡后再接事件；
    # question_parts 为提问原始 content 部件（多模态时含 media:// 引用，
    # 纯文本提问归一为单个 text 部件），前端重建气泡/补挂编辑入口用；
    # question_quotes 为本轮引用快照（选中文本引用到提问），前端
    # 重建引用卡片用；round 为本轮最终轮次号、model 为本轮生效
    # 聊天模型（round_started / round_model 帧均在回放起点之前，
    # 消费端收不到，必须随标记下发）——前端按轮次精确去重历史提问
    # 气泡、按 model 显示本轮消耗行模型名。
    # worker 模式由 evt 队列的 question_text/question_parts/
    # question_quotes/live_round_no/live_round_model/
    # live_round_started_at 事件同步到 stream 对应属性。
    marker = {"replay": True, "question_text": stream.question_text or ""}
    if stream.question_parts:
        marker["question_parts"] = stream.question_parts
    if stream.question_quotes:
        marker["question_quotes"] = stream.question_quotes
    if stream.live_round_no:
        marker["round"] = int(stream.live_round_no)
        # 编辑重发旧第 N 轮时历史可能尚有旧用量；即使新轮还没有
        # usage，也明确下发空绝对值，前端据此清除旧轮基线。
        marker["round_usage_total"] = copy.deepcopy(
            getattr(stream, "live_round_usage_total", None) or {}
        )
    # 原地重发替换关系（独立于轮次号门控）：运行任务是编辑重发时，前端
    # 据此撤掉被替换旧轮——不校验文本（编辑改了文本是常态；只凭轮次+文本
    # 裁剪会在文本不一致时漏裁，切回/刷新附接后旧轮与新轮重复显示）。
    # 普通/插入/续跑任务无此字段，老前端忽略未知字段，行为不变。
    replaces_round = getattr(stream, "target_round", None)
    if isinstance(replaces_round, int) and replaces_round > 0:
        marker["replaces_round"] = replaces_round
    # 轮次开始墙钟（epoch ms）：回放重建的节点时间戳都是“现在”，
    # 前端计时以此为下限，否则刷新一次就从 1s 重计。独立于轮次号
    # 门控下发（注册时已有近似值，确认后为精确值），确认前的附接
    # 也能拿到可用起点。
    started_at = getattr(stream, "live_round_started_at_ms", None)
    if isinstance(started_at, int) and started_at > 0:
        marker["round_started_at"] = started_at
    # getattr 防御：测试替身等最小 stream 桩可能没有该属性
    live_round_model = getattr(stream, "live_round_model", None)
    if live_round_model:
        marker["model"] = live_round_model
    # 回放结束标记配对：新前端据此关闭“回放去重窗口”，之后不再把
    # 流内容与历史已渲染节点做匹配（避免误删正常重复文本）；老前端
    # 忽略未知字段，行为不变。
    marker["replay_end_supported"] = True
    marker["replay_complete"] = replay_complete
    return marker


async def tool_chat_server(
    tool_request: ChatLLMRequest
) -> AsyncGenerator[str, None]:
    """聊天流式入口：后台生成任务 + 可重连消费。

    - 首个请求启动后台生成任务（默认派发到会话独立 worker 进程，
      CHAT_WORKER_MODE=inline 时回退主进程 asyncio 任务）；
    - 页面刷新后的重连请求（无用户消息）只订阅事件缓冲，从任务起点回放；
    - 携带新用户消息的请求会先平滑打断旧任务，再重新开始一轮生成。
    """
    session_id = normalize_session_id(getattr(tool_request, 'session_id', 'default'))
    tool_request.session_id = session_id
    async with _session_start_guard(session_id):
        stream, creating = await _prepare_chat_stream(tool_request)
    if stream is None:
        yield "data: [DONE]\n\n"
        return
    replay_start, replay_offset, replay_complete = stream.acquire_replay()
    try:
        if stream.done and not creating:
            seen = stream.seq  # 已完成的生成：不重复回放（内容已在 JSONL）
            replay_end_pending = False
        else:
            # 创建者尚未接收任何帧，必须从 0 消费；worker 可能在订阅前
            # 已推进到回放起点，跳过前缀会丢掉 round_started / round_model。
            seen = 0 if creating else replay_start
            if creating:
                replay_offset = 0
            if not creating:
                marker = _build_attach_marker(stream, replay_complete)
                yield f"data: {json.dumps(marker, ensure_ascii=False)}\n\n"
                # 紧凑快照：排空当前待回放段，连续分片合并后一次下发；
                # 排空后新到帧走下方 live 循环原样直通（实时语义不变）。
                drain_from = seen
                drain_t0 = time.monotonic()
                drained, seen, replay_offset = _drain_compact_replay(stream, seen, replay_offset)
                batches = _batch_sse_frames(drained)
                for batch in batches:
                    yield batch
                logger.info(
                    "附接回放紧凑快照：%d 帧 → %d 帧 / %d 批（%.0fms）",
                    seen - drain_from, len(drained), len(batches), (time.monotonic() - drain_t0) * 1000,
                )
                replay_end_pending = True
            else:
                replay_end_pending = False
        while True:
            # 追赶期批量下发：把当前积压帧按预算拼成一个 chunk。实时只有
            # 一帧待发时等价于原逐帧直通（首字延迟不变）；积压越多收益越大。
            pending = []
            pending_chars = 0
            while seen < stream.seq:
                chunk, seen, replay_offset, gap = stream.read_replay(seen, replay_offset)
                if gap:
                    pending.append(_REPLAY_GAP_WARNING)
                    pending_chars += len(_REPLAY_GAP_WARNING)
                pending.append(chunk)
                pending_chars += len(chunk)
                if pending_chars >= _SSE_REPLAY_BATCH_CHARS:
                    break
            if pending:
                yield "".join(pending)
            # 回放结束标记必须排在全部回放帧之后：批量下发可能一次没排空，
            # 此时不能提前发 replay_end（否则剩余回放帧被当成实时帧，去重窗口提前关闭）。
            if replay_end_pending and seen >= stream.seq:
                # 附接回放耗尽：此后均为实时帧（并发产生的新帧按到达顺序排在
                # 回放之后，前端按序消费匹配，不会误删）。
                replay_end_pending = False
                yield f"data: {json.dumps({'replay_end': True}, ensure_ascii=False)}\n\n"
            if stream.done and seen >= stream.seq:
                break
            # 心跳：模型长时间无增量输出时（长思考/慢工具/网关缓冲等），
            # SSE 连接会静默——nginx 等代理默认 60s 无数据即断连、浏览器
            # 也可能把静默连接判死，用户端表现为"任务被错误终止"。与手动
            # 压缩流一致，每 SSE_HEARTBEAT_SECONDS 发一帧 SSE 注释
            # （": ping"），前端按规范自动忽略注释行（readSseResponse 只
            # 解析 "data:" 行）。后台生成任务不受消费端影响，ping 仅用于
            # 保活链路与提示"任务仍在进行"。
            ping_due = False
            async with stream.cond:
                if seen >= stream.seq and not stream.done:
                    try:
                        await asyncio.wait_for(
                            stream.cond.wait(), timeout=_SSE_HEARTBEAT_SECONDS
                        )
                    except asyncio.TimeoutError:
                        pass
            if seen >= stream.seq and not stream.done:
                ping_due = True
            if ping_due:
                yield ": ping\n\n"
        yield "data: [DONE]\n\n"
    except asyncio.CancelledError:
        # 仅消费端被取消（页面刷新/关闭）：后台生成任务不受影响
        raise
    finally:
        if stream.task is not None and stream.task.done() and not stream.done:
            await stream.finish()
        stream.release_replay()


async def inject_user_message(session_id: str, message: dict) -> dict:
    """运行中注入用户消息（消息引导）的主进程入口。

    worker 模式：向会话 worker 发送 inject 命令，生成循环在下一轮检查点
    （工具结果处理完毕后）取出并作为新一轮用户消息继续；
    inline 模式：直接写入 _SessionStream 的注入队列。
    返回 {"ok": bool, "reason": str}；任务未运行时 ok=False（前端回退普通发送）。
    """
    session_id = normalize_session_id(session_id)
    if _generation_use_worker():
        proxy = peek_worker_proxy(session_id)
        if proxy is None:
            return {"ok": False, "reason": "not_running"}
        loop = asyncio.get_running_loop()
        acknowledged = loop.create_future()
        request_id = uuid.uuid4().hex

        def receive(event):
            if event.get("type") != "injected" or event.get("request_id") != request_id:
                return
            def resolve():
                if not acknowledged.done():
                    acknowledged.set_result(bool(event.get("ok")))
            loop.call_soon_threadsafe(resolve)

        proxy.add_handler(receive)
        try:
            if not proxy.inject_message(message or {}, request_id=request_id):
                return {"ok": False, "reason": "not_running"}
            accepted = await asyncio.wait_for(acknowledged, timeout=5)
            return {"ok": accepted, "reason": "" if accepted else "not_running"}
        except asyncio.TimeoutError:
            return {"ok": False, "reason": "ack_timeout"}
        finally:
            proxy.remove_handler(receive)
    stream = _get_session_stream(session_id)
    if stream is None or stream.done or not stream.is_running():
        return {"ok": False, "reason": "not_running"}
    stream.injected_messages.append(message or {})
    return {"ok": True}


async def cancel_injected_message(session_id: str, text: str, *, message_id: str = "") -> dict:
    """撤回一条尚未消费的运行中注入消息（消息引导提示行的 × 按钮）。

    worker 模式：发送 cancel_inject 命令并等待实际移除确认，优先按 ID、
    兼容按正文匹配；inline 模式：直接从 _SessionStream 注入队列
    移除。消息已被生成循环取走（已消费）时返回 ok=False，前端提示不可撤回。
    """
    session_id = normalize_session_id(session_id)
    target = (text or "").strip()
    if not target and not message_id:
        return {"ok": False, "reason": "empty"}
    if _generation_use_worker():
        proxy = peek_worker_proxy(session_id)
        if proxy is None:
            return {"ok": False, "reason": "not_running"}
        loop = asyncio.get_running_loop()
        acknowledged = loop.create_future()
        request_id = uuid.uuid4().hex

        def receive(event):
            if event.get("type") != "injected_cancelled" or event.get("request_id") != request_id:
                return
            def resolve():
                if not acknowledged.done():
                    acknowledged.set_result(bool(event.get("ok")))
            loop.call_soon_threadsafe(resolve)

        proxy.add_handler(receive)
        try:
            if not proxy.cancel_injected_message(target, message_id=message_id, request_id=request_id):
                return {"ok": False, "reason": "not_running"}
            removed = await asyncio.wait_for(acknowledged, timeout=5)
            return {"ok": removed, "reason": "" if removed else "not_found"}
        except asyncio.TimeoutError:
            return {"ok": False, "reason": "ack_timeout"}
        finally:
            proxy.remove_handler(receive)
    stream = _get_session_stream(session_id)
    if stream is None:
        return {"ok": False, "reason": "not_running"}
    removed = False
    remaining: deque = deque()
    while stream.injected_messages:
        item = stream.injected_messages.popleft()
        item_text = ""
        if isinstance(item, dict):
            item_text = content_part_to_text(item.get("content"), include_media_labels=False).strip()
        matches = item.get("message_id") == message_id if message_id and isinstance(item, dict) else item_text == target
        if not removed and matches:
            removed = True
            continue
        remaining.append(item)
    stream.injected_messages.extend(remaining)
    return {"ok": removed, "reason": "" if removed else "not_found"}


async def peek_injected_messages(session_id: str, *, timeout: float = 5) -> list[dict] | None:
    """查看尚未消费的注入消息（只读快照，不出队），供前端刷新后恢复提示行。

    返回 [{message_id, text, quotes, media}]；任务未运行时返回空列表。
    查询失败（worker IPC 超时）返回 None——调用方不得把未知当作空，
    否则会把仍在后端队列的消息误判丢失并转存，导致重复发送。
    """
    session_id = normalize_session_id(session_id)
    raw_items: list = []
    if _generation_use_worker():
        proxy = peek_worker_proxy(session_id)
        if proxy is None:
            return []
        loop = asyncio.get_running_loop()
        acknowledged = loop.create_future()
        request_id = uuid.uuid4().hex

        def receive(event):
            if event.get("type") != "injected_snapshot" or event.get("request_id") != request_id:
                return

            def resolve():
                if not acknowledged.done():
                    acknowledged.set_result(event.get("messages") or [])
            loop.call_soon_threadsafe(resolve)

        proxy.add_handler(receive)
        try:
            if not proxy.peek_injected_messages(request_id=request_id):
                return []
            raw_items = await asyncio.wait_for(acknowledged, timeout=timeout)
        except asyncio.TimeoutError:
            return None
        finally:
            proxy.remove_handler(receive)
    else:
        stream = _get_session_stream(session_id)
        if stream is None or stream.done:
            return []
        raw_items = list(stream.injected_messages)
    snapshot = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        try:
            text = content_part_to_text(item.get("content"), include_media_labels=False)
        except Exception:
            text = ""
        snapshot.append({
            "message_id": item.get("message_id") or "",
            "text": text or "",
            "quotes": item.get("quotes") or [],
            "media": _injected_media_refs(item.get("content")),
        })
    return snapshot


def _injected_media_refs(content: Any) -> list[dict]:
    """从注入消息 content 部件提取 media:// 引用（供前端恢复行缩略图）。"""
    found: list[dict] = []
    parts = content if isinstance(content, list) else []
    for part in parts:
        if not isinstance(part, dict):
            continue
        kind, url = None, None
        if part.get("type") == "image_url":
            kind, url = "image", (part.get("image_url") or {}).get("url")
        elif part.get("type") == "video_url":
            kind, url = "video", (part.get("video_url") or {}).get("url")
        elif part.get("type") == "input_audio":
            kind, url = "audio", (part.get("input_audio") or {}).get("data")
        if kind and isinstance(url, str) and url.startswith("media://"):
            found.append({"media_ref": url, "kind": kind})
    return found


async def _stop_saved_permission_tasks(session_id):
    """确认写者停止后，收尾权限快照与首个工具调用前的轮次检查点。

    写者存活时不抢写：用户“停止后立即重发”时新 generate 已接管 worker，
    此时强行为旧轮收尾会与新任务各写一份，造成重复轮次/轮号后移；把
    审批任务标 cancelled 也会让用户的“允许”落到已取消的任务上。
    """
    from memory import permission_store
    from memory.chat_memory import _pid_alive
    from factory.agent_runtime.permission_runtime import close_pending_native
    permission_store.pending(session_id)
    with permission_store.database() as db:
        ids = [row[0] for row in db.execute("SELECT id FROM tasks WHERE session=? AND state IN ('running','suspended') AND COALESCE(json_extract(data,'$.preview'),0)=0", (session_id,))]
    for task_id in ids:
        saved = permission_store.load_checkpoint(task_id)
        if not saved:
            continue
        # 检查点写者仍存活 = 新任务已接管该会话，收尾交给它自己做
        pending_round = saved.get("pending_round") or {}
        writer_pid = pending_round.get("writer_pid") if isinstance(pending_round, dict) else None
        if isinstance(writer_pid, int) and _pid_alive(writer_pid):
            logger.info(f"跳过审批任务收尾：任务 [{task_id}] 写者仍存活（新任务已接管）")
            continue
        current = permission_store.task(task_id)
        manager = await get_chat_memory_manager(session_id)
        original = current["data"].get("request", {})
        await manager.finish_saved_permission_round(
            saved.get("pending_round"), original.get("target_round"), original.get("insert_round"),
            require_dead_writer=True,
        )
        close_pending_native(task_id, session_id, "用户停止原任务")
        permission_store.set_task_state(task_id, "cancelled")
    from memory.chat_memory import chat_memory_file_exists
    if chat_memory_file_exists(session_id):
        manager = await get_chat_memory_manager(session_id)
        # require_dead_writer：worker 仍在写时不抢写（停止后立即重发场景：
        # 新 generate 已接管 worker，收尾交给它自己做，主进程只做采样性兜底）
        result = await manager.stop_current_round(
            recover_checkpoint=True, require_dead_writer=True)
        if result == "写者仍存活":
            logger.info(f"停止收尾跳过：会话 [{session_id}] 写者仍存活（新任务已接管）")


async def stop_chat_task(session_id, *, soft: bool = True):
    ''' 手动停止当前会话的聊天任务。

    三阶段设计（软/硬分离，让停止感知 ≤1 秒）：

    **软停止（soft=True，默认，立即返回）**
    1. 撤销写令牌（round lease）：本轮旧任务从此写不进历史，
       包括 300 秒后才返回的 MCP 工具、子 agent 迟到上报；
    2. 置中断标志（user_stop_requested / stop_requested）；
    3. 向 worker 发送 stop 命令（非阻塞 send，不等回执）；
    4. 主进程自己定稿本轮为 stopped（不等 worker 结账）。

    **硬停止（后台线程，不阻塞 HTTP）**
    等 worker 退出（超时强杀）、收尾权限快照、清理孤儿资源。
    它失败不影响已经完成的软停止：会话状态已经是 stopped，
    用户可以立即继续或发新消息。

    soft=False 为兼容路径：同步跑完硬停止（内部/运维调用）。
    '''
    session_id = normalize_session_id(session_id)
    stream = _get_session_stream(session_id)
    proxy = peek_worker_proxy(session_id) if _generation_use_worker() else None
    stop_generation = proxy.generation_seq() if proxy is not None else None

    # ---------- 阶段 1：软停止（全部是内存/短 IO 操作） ----------
    # 撤销写令牌：worker 模式下 lease 对象不共享，必须走侧车文件；
    # inline 模式下本进程有 lease 对象，直接 revoke（同时写侧车）。
    from factory.agent_runtime.round_lease import lease_path_for, read_lease_file, revoke_lease_file
    lease = getattr(stream, "round_lease", None) if stream is not None else None
    if lease is not None:
        lease.revoke("user_stop")
    stop_epoch: str | None = None
    try:
        from memory.chat_memory import _get_chat_history_file
        lease_path = lease_path_for(_get_chat_history_file(session_id))
        # 先记下停止时的 epoch：后面定稿要用它确认“还是同一轮”
        stop_epoch = str((read_lease_file(lease_path) or {}).get("epoch") or "") or None
        revoked = revoke_lease_file(lease_path, "user_stop")
        if revoked:
            logger.info(f"会话 [{session_id}] 写令牌已跨进程撤销，遗留写入将被丢弃")
        else:
            # 侧车无 epoch：说明本轮还没真正开始写（或本来就无任务）。
            # 后续 worker activate 仍会建新令牌，由 worker 侧 stop 命令打断。
            logger.info(f"会话 [{session_id}] 无可撤销的写令牌（本轮尚未开始写入）")
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"会话 [{session_id}] 撤销写令牌失败（继续停止）: {exc}")
    if stream is not None:
        stream.user_stop_requested = True
        stream.stop_requested = True
    if proxy is not None:
        # 非阻塞：只发 IPC 命令，不等 worker 回执
        try:
            proxy.request_stop(reason="user")
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"会话 [{session_id}] 发送 stop 命令失败（继续收尾）: {exc}")
    # 主进程自己定稿：不再等 worker 把轮次写完。令牌已撤销，worker 侧
    # 即使还在跑也写不进历史，不会双写。
    #
    # 但定稿本身要写整份 JSONL（大历史会到几十 MB），不能让它拖死响应：
    # 给 2s 上限，超时交给后台硬停止重试——用户已经能立即继续/发新消息。
    try:
        await asyncio.wait_for(
            _finalize_round_locally(session_id, "stopped", expected_epoch=stop_epoch),
            timeout=2.0,
        )
    except asyncio.TimeoutError:
        logger.warning(f"会话 [{session_id}] 软停止定稿超时（2s），转交后台硬停止重试")
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"会话 [{session_id}] 软停止定稿失败（后台硬停止会重试）: {exc}")
    # 立即结束本会话的主进程 stream：SSE 生成器马上退出，前端不需等旧
    # worker 收尾。旧轮迟到事件由 worker 代理的代次过滤丢弃，不会泄露到
    # 新轮的 stream。
    if stream is not None and not getattr(stream, "done", False):
        try:
            await stream.finish()
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"会话 [{session_id}] 软停止结束 stream 失败: {exc}")

    # ---------- 阶段 2：硬停止（后台，不阻塞调用方） ----------
    if soft:
        # 没有活跃生成、仅有 suspended 审批轮时，没有旧协程可供硬停止
        # 等待；直接在软停止中完成其轮次收尾，避免刷新后恢复入口错位。
        inline_active = bool(stream is not None and getattr(stream, "task", None) is not None
                             and not stream.task.done())
        if proxy is None and not inline_active:
            await _stop_saved_permission_tasks(session_id)
        _schedule_hard_stop(session_id, proxy, stop_epoch, stop_generation)
        return
    await _hard_stop(session_id, proxy, stop_epoch, stop_generation)


async def _finalize_round_locally(session_id: str, status: str = "stopped",
                                 expected_epoch: str | None = None) -> None:
    """主进程侧把当前轮定稿（不等 worker）。

    用 `.pending` 检查点恢复出完整轮次并写成 `stopped`。写令牌已撤销，
    worker 侧即使后续收尾也写不进（会被 `_assert_lease_writable` 丢弃），
    所以不会出现两份轮次。

    `expected_epoch`：仅当侧车 epoch 仍是停止时刻的那个才定稿。
    硬停止是后台执行，期间用户可能已经发了新消息（新轮已重新 activate
    lease），此时 `.pending` 属于新轮，直接以 stopped 收尾会错杀正常新轮。
    """
    from memory.chat_memory import chat_memory_file_exists, _get_chat_history_file
    if not chat_memory_file_exists(session_id):
        return
    if expected_epoch:
        from factory.agent_runtime.round_lease import lease_path_for, read_lease_file
        data = read_lease_file(lease_path_for(_get_chat_history_file(session_id)))
        current = (data or {}).get("epoch")
        if current and current != expected_epoch:
            logger.info(
                f"会话 [{session_id}] 定稿跳过：新轮已接管（{current} != {expected_epoch}）"
            )
            return
    manager = await get_chat_memory_manager(session_id)
    try:
        # check_lease=False：本方法就是软停止的执行体，令牌刚刚被撤销，
        # 若再校验会把“合法的定稿写入”也拦掉。
        result = manager._finish_current_round(status, recover_checkpoint=True, check_lease=False)
        logger.info(f"会话 [{session_id}] 本地定稿完成：{result}")
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"会话 [{session_id}] 本地定稿异常: {exc}")


def _schedule_hard_stop(session_id: str, proxy, stop_epoch: str | None = None,
                        stop_generation: int | None = None) -> None:
    """把硬停止丢到后台线程，不占 HTTP 请求。"""
    import threading

    loop = _capture_event_loop()

    def _runner() -> None:
        try:
            if loop is not None and loop.is_running():
                asyncio.run_coroutine_threadsafe(_hard_stop(session_id, proxy, stop_epoch, stop_generation), loop)
            else:  # 事件循环不可用：新建一个跑完就关
                asyncio.run(_hard_stop(session_id, proxy, stop_epoch, stop_generation))
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"会话 [{session_id}] 硬停止失败（不影响软停止）: {exc}")

    threading.Thread(
        target=_runner, name=f"chat-hard-stop-{session_id}", daemon=True
    ).start()


def _capture_event_loop():
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        try:
            return asyncio.get_event_loop_policy().get_event_loop()
        except Exception:  # noqa: BLE001
            return None


async def _hard_stop(session_id: str, proxy, stop_epoch: str | None = None,
                     stop_generation: int | None = None) -> None:
    """资源层收尾：等 worker 退出、收尾权限快照、清理孤儿。

    失败不向上抛：软停止已经完成，用户侧状态已正确；这里只是资源回收。
    """
    try:
        stream = _get_session_stream(session_id)
        # 后台重试一次定稿：软停止那边可能因 2s 超时未完成。
        # expected_epoch 保证新轮已接管时不会错杀新轮。
        try:
            await _finalize_round_locally(session_id, "stopped", expected_epoch=stop_epoch)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"会话 [{session_id}] 硬停止定稿重试失败: {exc}")
        if stream is not None and not proxy:
            # inline 模式：取消后台生成任务（工具已挪到工作线程，cancel 在
            # 下一个 await 点生效；写令牌已撤销，收尾写入会被丢弃）
            task = getattr(stream, "task", None)
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception as exc:  # noqa: BLE001
                    logger.warning(f"会话 [{session_id}] 生成任务退出异常（已忽略）: {exc}")
        if proxy is not None:
            still_owner = await _wait_worker_idle(
                proxy, timeout=15.0, expected_generation=stop_generation)
            if not still_owner:
                logger.info(f"会话 [{session_id}] 新任务已接管，旧硬停止流程退出")
                return
        await _stop_saved_permission_tasks(session_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"会话 [{session_id}] 硬停止收尾异常（已忽略）: {exc}")
