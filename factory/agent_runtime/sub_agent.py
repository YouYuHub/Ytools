"""子智能体（sub agent）运行时：SubAgentContext + SubAgentRunner。

设计依据：docs/sub_agent_v1.md。核心原则：

- 共享的是不可变配置与无状态纯函数，隔离的是可变执行态：
  SubAgentContext 在派发时刻固化工具快照/限制/回调/取消令牌；子任务私有的
  messages/todo/usage/rounds 全部收敛在 Runner 实例属性内，不写全局。
- 层级取消：父级停止（stop_checker）→ 取消全部子任务；单个子任务超时/
  轮次上限/流错误 → 只终止自己，不向父级传播。有效执行时限到期后由
  run_sub_agent_batch 兜底补写 done 事件（runner.done_emitted 防重复）。
- 子任务不直接持有 chat_memory：所有事件经 emit_event 回调进入父循环
  （父循环负责 timestamp 补齐 + SSE 推送 + JSONL 落盘，写入发生在事件循环
  的同步守卫块内，禁止工作线程写历史）。
- 复用父循环同款基建：parse_sse_event / merge_tool_call_delta /
  copy_for_request（思考回传契约）/ execute_tool_round（线程池 MCP 执行）/
  超大结果拒绝阈值与反馈文案，保证父/子循环行为一致、不发生漂移。
"""
# from __future__ import annotations

from chat.protocols import supports_model, normalize_api_type
from chat.protocols import native_store
import asyncio
import copy
from pathlib import Path
import json
import re
import time
import uuid
from dataclasses import dataclass, field, replace
from typing import Any, Awaitable, Callable, Dict

from chat.chat_llm import ChatLLM
from config import ChatLLMRequest
from env_manager import (
    get_model_config,
    require_default_chat_config,
    get_role_headers,
    get_role_parameter,
    get_role_selection,
    inject_custom_headers_into_config,
    load_var,
)
from util.timestamp_utils import now_str
from memory import file_history as _file_history
from memory.file_memory import (
    native_doc_batch_limit_error,
    retire_native_document_parts,
)

from factory.agent_runtime.builtin_tools import (
    RUN_COMMAND_NAME,
    COMMAND_TOOL_NAMES,
    READ_MEDIA_NAME,
    READ_DOCUMENT_NAME,
    SUB_AGENT_TOOL_NAME,
    TODO_TOOL_NAME,
    collect_injected_media_keys,
    execute_read_media,
    execute_read_document,
    load_any_media_model_part,
    model_tool_output_char_budget,
    document_output_token_budget,
    resolve_default_command_shell,
    normalize_todo_items,
    retire_prior_video_parts,
    assemble_injected_media_parts,
    try_execute_builtin_command_tool,
    try_execute_builtin_file_tool,
)
from factory.agent_runtime.chat_runtime import (
    UsageAccumulator,
    build_request_messages,
    copy_for_request,
    # log_upstream_assistant_messages,  # 临时核对 API 消息时启用
    estimate_send_context_tokens,
    estimate_text_tokens,
    load_tool_call_stream_timeout,
    merge_function_call_delta,
    merge_tool_call_delta,
    parse_sse_event,
    resolve_config_max_input_tokens,
    resolve_model_max_input_tokens,
)
from factory.agent_runtime.context_compaction import (
    build_oversized_tool_feedback,
    load_context_compaction_settings,
    make_oversized_result_preview,
    resolve_oversized_result_token_threshold,
    compact_active_round_context_if_needed,
)
from factory.system_prompt import build_sub_agent_system_text
from factory.agent_runtime.todo_runtime import TodoLoopGuard, TodoContext
from factory.agent_runtime.tool_control import run_sync_tool
from factory.agent_runtime.text_tool_call import TextToolCallBuffer, text_tool_call_reminder
from factory.agent_runtime.tool_executor import (
    execute_tool_round,
    normalize_tool_calls,
    prepare_tool_execution,
)

from util.media_limits import limit_media_messages, get_media_limits
from util.logger import get_logger

logger = get_logger("factory.agent_runtime.sub_agent")



@dataclass
class SubAgentContext:
    """子任务派发配置（不可变；派发时刻固化，子任务内不随外部变化）。"""

    # 身份
    agent_id: str
    parent_agent_id: str          # V1 恒 "main"
    parent_tool_call_id: str
    parent_tool_index: int        # 父级 parsed_tools 枚举 index（tool_results 排序用）
    agent_index: int              # 本轮第几个子任务（0 起，展示用）
    session_id: str
    # 任务
    task: str
    initial_todo: list[dict[str, Any]] | None
    # 工具（父级本轮快照，已剔除 sub_agent 与 ask_user）
    tools: list[dict[str, Any]]
    tool_servers: Dict[str, str]
    # 限制
    max_rounds: int
    timeout_seconds: float
    reply_max_chars: int
    # 回调（父循环注入）
    emit_event: Callable[[dict[str, Any]], Awaitable[None]]  # JSONL 追加 + SSE 推送
    stop_checker: Callable[[], bool]                          # 父级停止信号查询
    # 父级当轮聊天模型的视觉能力（派发时刻固化）：子任务 read_media 可用性
    # 判定优先用父级传入值；sub_agent_model 独立子模型配置可在执行时再覆盖判定
    parent_vision_enabled: bool | None = None
    # V2 文件版本链：父级会话轮次号（子任务内文件工具入链标注 round 用）
    parent_round_number: int = 0
    permission_runtime: Any = None
    # 取消令牌：要求本子任务停止时 set()
    cancel_token: asyncio.Event = field(default_factory=asyncio.Event)
    # 单个子任务的用户停止，与父级停止/超时分别判定。
    user_stop_requested: bool = False
    timeout_requested: bool = False
    file_access: Any = None
    # 模型可见名称到 MCP 原始工具名的映射，供子任务调用时还原协议名称。
    tool_original_names: Dict[str, str] = field(default_factory=dict)
    reply_token_budget: int = 0
    # 接续派发（sub_agent 传 agent_id）：True 时 resume_state 为上次落盘状态，
    # Runner 从中恢复 messages/todo/协议上下文后，把本次 task 作为新 user 消息追加续跑。
    is_resume: bool = False
    resume_state: dict[str, Any] | None = None

    def stop_requested(self) -> bool:
        """本子任务是否被要求停止（父级停止 或 取消令牌置位）。"""
        try:
            parent_stop = bool(self.stop_checker())
        except Exception:
            parent_stop = False
        return parent_stop or self.cancel_token.is_set()


@dataclass
class SubAgentResult:
    agent_id: str
    parent_tool_call_id: str
    status: str          # done|error|stopped|interrupted|timeout|max_rounds
    final_reply: str     # 返回给父级的文本（超时/中断时为"进展+未完成原因"说明）
    rounds: int
    usage_total: dict[str, Any]
    error: str | None


def new_agent_id(existing: set[str] | None = None) -> str:
    """生成 agent_<8hex> 子智能体实例 ID；提供 existing 时保证轮内唯一。"""
    used = existing or set()
    for _ in range(16):
        candidate = f"agent_{uuid.uuid4().hex[:8]}"
        if candidate not in used:
            return candidate
    # 16 次仍冲突（理论上不可能）：退化为完整 hex
    candidate = f"agent_{uuid.uuid4().hex}"
    while candidate in used:
        candidate = f"agent_{uuid.uuid4().hex}"
    return candidate


def load_sub_agent_limits() -> dict[str, Any]:
    """实时读取 sub_agent 配置（load_var 口径与全仓一致）。"""
    from config import (
        DEFAULT_SUB_AGENT_MAX_CONCURRENT,
        DEFAULT_SUB_AGENT_MAX_ROUNDS,
        DEFAULT_SUB_AGENT_REPLY_MAX_CHARS,
        DEFAULT_SUB_AGENT_TIMEOUT_SECONDS,
    )

    def _int(name: str, default: int, minimum: int) -> int:
        try:
            value = int(load_var(name, default))
        except (TypeError, ValueError):
            return int(default)
        return value if value >= minimum else int(default)

    max_rounds = _int("SUB_AGENT_MAX_ROUNDS", DEFAULT_SUB_AGENT_MAX_ROUNDS, 0)
    max_concurrent = _int("SUB_AGENT_MAX_CONCURRENT", DEFAULT_SUB_AGENT_MAX_CONCURRENT, 1)
    reply_max_chars = _int("SUB_AGENT_REPLY_MAX_CHARS", DEFAULT_SUB_AGENT_REPLY_MAX_CHARS, 256)
    try:
        timeout_seconds = float(load_var("SUB_AGENT_TIMEOUT_SECONDS", DEFAULT_SUB_AGENT_TIMEOUT_SECONDS))
    except (TypeError, ValueError):
        timeout_seconds = float(DEFAULT_SUB_AGENT_TIMEOUT_SECONDS)
    return {
        "max_rounds": max_rounds,
        "max_concurrent": max_concurrent,
        "timeout_seconds": timeout_seconds,
        "reply_max_chars": reply_max_chars,
    }


def load_sub_agent_retry_limits() -> dict[str, int]:
    """读取子智能体交付保障重试配置（.env 可配，前端聊天设置可改）。

    - final_reply_max_attempts：空收尾重试上限（0/负=不限制）——
      子任务收尾轮最终回复为空时注入内部消息让子模型再次交付；
    - stream_error_max_attempts：流式错误断点续跑上限（0/负=不限制）——
      模型调用出错后注入内部消息从已有进度继续（工具轨迹/todo 不丢失）；
    - todo_remind_max：todo 未完成提醒上限——只对「模型创建/更新过的计划」
      生效（父级预置但从未被触碰的计划不拦截有效交付）；成功执行其他工具后
      额度重置，单纯更新计划不重置；额度耗尽仍直出交付则自动标 done 收官
      （0=关闭提醒直接放行，负=无限提醒直到模型亲口收官）。

    三项重试受已启用的轮次/超时限制约束；两项限制均为 0 时由用户手动停止。
    """
    from config import (
        DEFAULT_SUB_AGENT_FINAL_REPLY_RETRY_MAX,
        DEFAULT_SUB_AGENT_STREAM_ERROR_RETRY_MAX,
        DEFAULT_SUB_AGENT_TODO_REMIND_MAX,
    )

    def _int(name: str, default: int) -> int:
        try:
            return int(load_var(name, default))
        except (TypeError, ValueError):
            return int(default)

    return {
        "final_reply_max_attempts": _int(
            "SUB_AGENT_FINAL_REPLY_RETRY_MAX", DEFAULT_SUB_AGENT_FINAL_REPLY_RETRY_MAX
        ),
        "stream_error_max_attempts": _int(
            "SUB_AGENT_STREAM_ERROR_RETRY_MAX", DEFAULT_SUB_AGENT_STREAM_ERROR_RETRY_MAX
        ),
        "todo_remind_max": _int(
            "SUB_AGENT_TODO_REMIND_MAX", DEFAULT_SUB_AGENT_TODO_REMIND_MAX
        ),
    }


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


def _collect_usage(accumulator: UsageAccumulator) -> dict[str, Any]:
    total: dict[str, Any] = {}
    accumulator.merge_to(total, _merge_usage_values)
    return total


def _format_result_text(result: Any) -> str:
    if isinstance(result, dict):
        # 内置文件工具的展示用 diff 与版本链入链数据：只推送前端与落盘，不进入子模型上下文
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


# 子任务任务文本中的 media:// 引用提取（子任务 read_media 安全边界数据源）：
# 父模型派发任务时会把可回读的媒体引用写进 task 文本（如「读取 media://a.png」），
# 子模型只允许读取这些引用（与父级"当前任务引用集"口径一致——子任务上下文中
# 没有其他来源），非引用（本地路径/http 直链）不受此过滤限制
_MEDIA_REFERENCE_IN_TEXT_RE = re.compile(r"media://[^\s<>()\"'`。，！？；、）】》]+")

READ_MEDIA_REJECTION_MESSAGE = (
    "当前子任务模型不支持视觉（vision=false），read_media 工具不可用、"
    "不要再次调用；请在最终回复中说明无法查看媒体内容。"
)


def resolve_sub_agent_vision_enabled(parent_vision_enabled: bool | None) -> bool:
    """解析子任务的视觉能力（实际执行子任务的模型为准）。

    - sub_agent_model 已配置为独立模型且配置有效（存在、协议为
      chat-completions，与 _resolve_request_model_config 回退链一致）
      → 按该模型 vision 判定——子模型不支持视觉时，无论父级是否支持/
        是否启用 read_media，子任务都不应看到该工具；
    - 未配置/配置失效/协议不符 → 继承父级聊天模型口径（parent_vision_enabled；
      未传 None 时保守视为支持）。

    判定失败（异常/配置缺失）保守视为支持，避免误禁工具（与工厂层保守口径一致）。
    """
    try:
        selection = get_role_selection("sub_agent_model") or {}
        provider = selection.get("ownership_name")
        model = selection.get("model_name")
        if provider and model:
            chat_config = get_model_config(str(provider), str(model))
            if (
                isinstance(chat_config, dict)
                and supports_model(chat_config)
            ):
                return bool(chat_config.get("vision", False))
    except Exception:
        pass
    return parent_vision_enabled if parent_vision_enabled is not None else True


def describe_sub_agent_model() -> str | None:
    """当前子任务模型的展示名（`provider/model_name`），供 start/model_call 事件携带。

    - sub_agent_model 角色已配置且有效（与 _resolve_request_model_config /
      resolve_sub_agent_vision_enabled 同口径）→ 返回展示名；
    - 未配置/配置失效/协议不符 → 返回 None（= 与父级聊天模型相同）；
    - 解析失败保守返回 None（展示缺失不影响任务执行）。

    前端据此在子任务头 hover 中显示实际执行模型；缺字段的老数据视为未知。
    """
    try:
        selection = get_role_selection("sub_agent_model") or {}
        provider = selection.get("ownership_name")
        model = selection.get("model_name")
        if provider and model:
            chat_config = get_model_config(str(provider), str(model))
            if isinstance(chat_config, dict) and supports_model(chat_config):
                return f"{provider}/{model}"
    except Exception:
        pass
    return None


def _collect_task_media_references(task: str) -> list[str]:
    """按出现顺序收集任务文本中的 media:// 引用（去重）。

    子任务的安全边界数据源：子任务上下文完全独立（只有 task 一条 user 消息），
    能看到的媒体引用只可能出现在任务文本里——父模型据此引用派发，子模型
    读取该集合之外的 media:// 引用没有意义（也防止任务文本被注入引用做越权探测）。
    """
    if not isinstance(task, str):
        return []
    refs: list[str] = []
    for match in _MEDIA_REFERENCE_IN_TEXT_RE.finditer(task):
        ref = match.group(0).rstrip("。，！？;；,)")
        if ref and ref not in refs:
            refs.append(ref)
    return refs


def _format_initial_todo_hint(items: list[dict[str, Any]]) -> str:
    """把父级预置计划渲染为注入文案（随第二条 user 消息进入子模型上下文）。

    预置计划过去只存在于 Runner 内部状态：收尾时才被突击检查「计划未完成」，
    而子模型对此毫不知情（现场表现：模型困惑地补一次 todo_write 再重复交付）。
    注入后计划可见，与收尾处「未触碰的预置计划不拦截有效交付」规则配套。
    """
    lines: list[str] = []
    for index, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            continue
        content = str(item.get("content") or item.get("id") or "").strip()
        if not content:
            continue
        status = str(item.get("status") or "pending")
        marker = {"done": "[已完成]", "in_progress": "[进行中]"}.get(status, "[待办]")
        lines.append(f"{index}. {marker} {content}")
    if not lines:
        return ""
    return (
        "【预置计划】父智能体为本任务预置了以下参考计划（可参照推进，"
        "也可按实际情况调整；如需更新进度或调整计划，请调用 todo 工具"
        "全量提交列表）：\n"
        + "\n".join(lines)
        + "\n任务完成后直接给出最终回复即可。"
    )


def _tool_definition_name(tool_def: Any) -> str:
    """从工具定义 dict 取函数名（畸形定义返回空串）。"""
    if not isinstance(tool_def, dict):
        return ""
    function_info = tool_def.get("function")
    if isinstance(function_info, dict):
        return str(function_info.get("name") or "")
    return str(tool_def.get("name") or "")


class SubAgentRunner:
    """单个子任务的精简 Agent 循环（职责划分对齐 V2 的 AgentRunner 设计）。"""

    def __init__(self, context: SubAgentContext):
        self.context = context
        # 子智能体必须有自己的系统提示词：明确角色、工具边界和交付格式。
        # 派发任务作为 user 消息传入，避免把任务文本提升为系统指令；两者
        # 都进入上下文预算预检与实际上游请求。
        self.messages: list[dict[str, Any]] = [
            {"role": "system", "content": build_sub_agent_system_text()},
            {"role": "user", "content": context.task},
        ]
        self.todo: list[dict[str, Any]] = list(context.initial_todo or [])
        # 父级预置计划必须对子模型可见：过去它只存在于 Runner 内部状态，
        # 收尾时的「计划未完成」提醒对模型而言凭空出现——现场表现是模型
        # 困惑地补一次 todo_write 再重复交付一遍。注入为第二条 user 消息
        #（_internal 仅本地标记，构造请求前剥离；配合收尾处「未触碰的
        # 预置计划不拦截有效交付」规则，见 _run_inner 收尾分支）。
        if self.todo:
            todo_hint = _format_initial_todo_hint(self.todo)
            if todo_hint:
                self.messages.append({
                    "role": "user",
                    "content": todo_hint,
                    "_internal": True,
                    "_todo_initial_hint": True,
                })
        self.usage_accumulator = UsageAccumulator()
        self.rounds = 0
        self.started_at = now_str()
        self._started_monotonic = time.monotonic()
        self._restored_active_seconds = 0.0
        self._execution_started = False
        self._paused_baseline = 0.0
        self._activity = "queued"
        self._activity_detail = ""
        self._last_activity = time.monotonic()
        self._file_conflicts: list[str] = []
        self.done_emitted = False
        self.start_emitted = False
        self._seq = 0
        self._status = "done"
        self._error: str | None = None
        self._final_reply = ""
        self._live_content = ""
        self._consecutive_oversized = 0
        # 交付保障重试计数（配置见 load_sub_agent_retry_limits）：
        # - 空收尾重试 / 流错误续跑：累计计数，耗尽按 error 收尾；
        # - todo 提醒：执行其他工具后重置，单纯改写计划不获得新额度
        self._final_reply_retries_used = 0
        self._stream_error_retries_used = 0
        self._todo_remind_used = 0
        # D：todo 提醒前那次交付正文暂存（仅非空才存）。提醒后模型若只做
        # todo 台账、无实质新工作（执行其他工具即失效），且收口输出为空，
        # 则复用它收尾，免掉空收尾重试循环。
        self._remind_stash: str | None = None
        self._todo_loop_guard = TodoLoopGuard()
        self._todo_context = TodoContext()
        self._text_tool_call_retries = 0
        self._responses_context = None
        self._active_provider_state = None
        self.permission_runtime = context.permission_runtime
        self._permission_resume = None
        self._permission_replaying = False
        if self.permission_runtime:
            from memory.permission_store import load_checkpoint
            self._permission_resume = load_checkpoint(self.permission_runtime.id, context.agent_id)
            if self._permission_resume:
                # 接续派发复用 agent_id：同任务内上次调用的挂起检查点可能残留，
                # 必须按 parent_tool_call_id 归属校验，不匹配说明是上次调用的残留，丢弃。
                if self._permission_resume.get("parent_tool_call_id") != context.parent_tool_call_id:
                    self._permission_resume = None
            if self._permission_resume:
                self.messages = self._permission_resume["messages"][:-1]
                self.rounds = self._permission_resume["rounds"] - 1
                self._seq = self._permission_resume["seq"] - 1
                self.start_emitted = True
                self._responses_context = self._permission_resume.get("responses_context")
                api_type = self._permission_resume.get("api_type", "chat-completions")
                self._api_type, self._is_messages, self._is_responses = api_type, api_type == "messages", api_type == "responses"
                self._active_provider_state = self._permission_resume["messages"][-1].get("provider_state")
                self.todo = self._permission_resume.get("todo", self.todo)
                self._restored_active_seconds = max(0.0, self._permission_resume.get("active_seconds", 0))
                self._started_monotonic -= self._restored_active_seconds
                for usage in self._permission_resume.get("usage", []):
                    self.usage_accumulator.collect({"usage": usage})
        # 计划是否被模型触碰过（成功调用 todo_write 即置位）：收尾提醒只
        # 约束「模型知情且维护过」的计划；父级预置但从未被触碰的计划属隐藏
        # 状态，不拦截有效交付（否则模型完成工作后会被迫补计划再重复交付）
        self._todo_touched = False
        self._retry_limits = load_sub_agent_retry_limits()
        # read_media 数据注入坐标（子任务版，与父循环同语义）：
        # pending_parts 为 (reference, quality, start_time, end_time) 坐标，
        # 工具结果统一处理后现场加载 base64 部件注入为 user 消息（仅内存，
        # 不落盘）；视频区间读取的坐标含区间；injected_refs 防重复读取
        # （键带区间：同视频不同区间是新的读取）；滚动窗口只保留最近 5 个
        self.read_media_pending_parts: list[tuple[str, Any, Any, Any, str]] = []
        self._loaded_media_parts = {}
        self.read_media_injected_refs: set[str] = set()
        # read_document 原生分支待注入部件（模型支持该文档类型时）
        self.native_doc_pending_parts: list[Any] = []
        self.native_doc_pending_bytes = 0
        # 任务文本中的 media:// 引用集合：子任务 read_media 的安全边界数据源
        #（父模型派发任务时把可回读引用写进 task，子模型只能读这些）
        self.task_media_references: set[str] = set(
            _collect_task_media_references(context.task)
        )
        # 子任务模型的视觉能力（派发时由父级传入；None=派发方未判定，执行时兜底解析）
        self._vision_enabled: bool | None = getattr(
            context, "parent_vision_enabled", None
        )
        # 接续累计基线（本次调用内计数器从 0 起按增量预算；落盘时基线+增量合并为累计视图）
        self._rounds_total_base = 0
        self._active_seconds_base = 0.0
        self._usage_total_base: dict[str, Any] = {}
        self._resumed_invocation = 0
        self._resumed_status: str | None = None
        self._resume_protocol_gated = False
        self._restored_source_key: str | None = None
        self._restored_api_type: str | None = None
        self._restored_responses_seen_ids: list[str] | None = None
        self._restored_provider_state: Any = None
        self._last_source_key: str | None = None
        if context.is_resume and isinstance(context.resume_state, dict):
            self._restore_persisted_state(context.resume_state)

    def _restore_persisted_state(self, state: dict[str, Any]) -> None:
        """接续恢复：从上次落盘状态重建可续跑运行态（docs/sub_agent_v1.md §接续）。

        - messages：深拷贝 + 工具调用配对修复（上次若因 stopped/timeout/error
          退出，末尾可能有孤立 assistant(tool_calls)，直接发上游会被 400 拒绝）；
        - 本次 task 作为新 user 消息追加到末尾（子模型看到完整历史 + 增量目标）；
        - todo：父级本次显式传了 todo 则替换（并重新注入计划提示），否则沿用恢复值；
        - rounds/计时/用量按“本次增量”从零起计，落盘时与基线合并为累计视图；
        - 协议上下文（responses seen_ids / provider_state）暂存，待 _run_inner
          解析出本次实际模型配置后再做源一致性门控（模型/协议变了就回退纯本地重放）。
        - 同一次调用的审批挂起重放优先：如果 _permission_resume 有效（本次调用
          中途挂起后正在重试），消息/计划沿用检查点精确重放，本函数只补累计基线
          （挂起时不写 sidecar，重试读到的仍是上一次调用结束态，计数不双计）。
        """
        from factory.agent_runtime.chat_runtime import sanitize_tool_call_pairing
        if self._permission_resume:
            self._rounds_total_base = int(state.get("rounds_total") or 0)
            try:
                self._active_seconds_base = max(0.0, float(state.get("active_seconds_total") or 0))
            except (TypeError, ValueError):
                self._active_seconds_base = 0.0
            base_usage = state.get("usage_total")
            self._usage_total_base = copy.deepcopy(base_usage) if isinstance(base_usage, dict) else {}
            self._resumed_invocation = int(state.get("invocation_count") or 0) + 1
            self._resumed_status = state.get("status")
            for ref in state.get("task_media_references") or []:
                if isinstance(ref, str) and ref.startswith("media://"):
                    self.task_media_references.add(ref)
            return
        restored = copy.deepcopy(state.get("messages") or [])
        try:
            restored, _dropped = sanitize_tool_call_pairing(restored)
        except Exception as exc:
            logger.warning(f"子任务接续配对修复失败（agent_id={self.context.agent_id}）: {exc}")
        # 恢复的消息必须以 system 开头（落盘时保证；防御旧/坏数据）
        if not restored or not isinstance(restored[0], dict) or restored[0].get("role") != "system":
            raise ValueError(f"子智能体 {self.context.agent_id} 的历史状态缺少系统提示，已拒绝接续")
        self.messages = restored
        self.todo = copy.deepcopy(state.get("todo") or [])
        self._todo_touched = bool(state.get("todo_touched"))
        if self.context.initial_todo is not None:
            # 本次显式传了新计划：替换旧计划并重新注入提示（旧提示消息先清理，避免新旧混杂）
            self.messages = [m for m in self.messages if not (isinstance(m, dict) and m.get("_todo_initial_hint"))]
            self.todo = list(self.context.initial_todo)
            self._todo_touched = False
            todo_hint = _format_initial_todo_hint(self.todo)
            if todo_hint:
                self.messages.append({"role": "user", "content": todo_hint, "_internal": True, "_todo_initial_hint": True})
        # 本次增量任务：作为新 user 消息追加（恢复的 context_item_id 保留，
        # 新消息的 id 由 responses assign_ids 在首次请求时补齐）
        self.messages.append({"role": "user", "content": self.context.task})
        self._rounds_total_base = int(state.get("rounds_total") or 0)
        try:
            self._active_seconds_base = max(0.0, float(state.get("active_seconds_total") or 0))
        except (TypeError, ValueError):
            self._active_seconds_base = 0.0
        base_usage = state.get("usage_total")
        self._usage_total_base = copy.deepcopy(base_usage) if isinstance(base_usage, dict) else {}
        self._resumed_invocation = int(state.get("invocation_count") or 0) + 1
        self._resumed_status = state.get("status")
        self._restored_source_key = state.get("source_key")
        self._restored_api_type = state.get("api_type")
        seen = state.get("responses_seen_ids")
        self._restored_responses_seen_ids = list(seen) if isinstance(seen, list) else None
        self._restored_provider_state = copy.deepcopy(state.get("active_provider_state"))
        # 媒体白名单：历史引用 ∪ 本次 task 引用（剥离占位符里提到的引用可重新读取）
        for ref in state.get("task_media_references") or []:
            if isinstance(ref, str) and ref.startswith("media://"):
                self.task_media_references.add(ref)
        restored_refs = state.get("read_media_injected_refs")
        if isinstance(restored_refs, list):
            self.read_media_injected_refs = {r for r in restored_refs if isinstance(r, str)}
        # 文件读指纹：作为本轮 SubAgentFileAccess 的初始基线（setdefault，不覆盖
        # 同批更新鲜的读取；写时 expected_hash 校验仍会拦截过期基线并提示重读）
        file_reads = state.get("file_reads")
        access = getattr(self.context, "file_access", None)
        if isinstance(file_reads, dict) and access is not None and hasattr(access, "files"):
            try:
                with access.lock:
                    for path, content_hash in file_reads.items():
                        if not isinstance(path, str) or not isinstance(content_hash, str):
                            continue
                        entry = access.files.setdefault(path, {"reads": {}})
                        entry.setdefault("reads", {}).setdefault(self.context.agent_id, content_hash)
            except Exception as exc:
                logger.warning(f"子任务接续注入文件读基线失败（agent_id={self.context.agent_id}）: {exc}")

    def _gate_resumed_protocol_state(self, model_config: dict[str, Any] | None) -> None:
        """接续协议门控（_run_inner 解析出本次模型配置后调用一次）。

        - 计算本次 source_key（模型/端点/账户身份），与恢复值比对；
        - 一致：恢复 responses seen_ids（远端 previous_response_id 链不断）与
          provider_state（原生回放不断）；若远端有上次中断遗留的未确认请求
          （pending_request_ref），先 invalidate 回退本地重建，避免恢复报错；
        - 不一致/缺失：剥离恢复消息中的 provider_state 并丢弃 seen_ids，
          本次按纯本地上下文重放（各协议既有回退路径天然支持）。
        """
        if self._resume_protocol_gated or not self._resumed_invocation:
            return
        self._resume_protocol_gated = True
        try:
            from chat.protocols.responses_store import source_key, load_state, invalidate
        except Exception as exc:
            logger.warning(f"子任务接续协议门控不可用，回退本地重放: {exc}")
            self._restored_responses_seen_ids = None
            self._restored_provider_state = None
            return
        current_key = None
        try:
            current_key = source_key(model_config or {}) if isinstance(model_config, dict) else None
        except Exception:
            current_key = None
        current_api = normalize_api_type((model_config or {}).get("apiType")) if isinstance(model_config, dict) else None
        try:
            restored_api = normalize_api_type(self._restored_api_type) if self._restored_api_type else None
        except Exception:
            restored_api = self._restored_api_type
        match = bool(current_key and self._restored_source_key and current_key == self._restored_source_key
                     and (not restored_api or not current_api or current_api == restored_api))
        if not match:
            for message in self.messages:
                if isinstance(message, dict):
                    message.pop("provider_state", None)
            self._restored_responses_seen_ids = None
            self._restored_provider_state = None
            self._active_provider_state = None
            return
        self._active_provider_state = self._restored_provider_state
        if self._restored_responses_seen_ids is not None and current_api == "responses":
            scope = "sub_agent:" + self.context.agent_id
            try:
                pending = (load_state(self.context.session_id, scope) or {}).get("pending_request_ref")
            except Exception:
                pending = None
            if pending:
                try:
                    invalidate(self.context.session_id, "子任务接续：上次运行中断在请求中，按本地上下文重建链", scope)
                except Exception as exc:
                    logger.warning(f"子任务接续远端链重置失败: {exc}")
                self._restored_responses_seen_ids = None
                return
            self._responses_context = {"scope": scope, "turn_uid": uuid.uuid4().hex,
                                       "seen_ids": list(self._restored_responses_seen_ids), "initialized": True}

    def _build_persisted_state(self) -> dict[str, Any]:
        """组装本次结束时的可续跑状态（含本轮快照；调用方负责写盘）。"""
        from factory.agent_runtime.chat_runtime import sanitize_tool_call_pairing
        from memory.sub_agent_store import strip_media_for_persist
        messages = copy.deepcopy(self.messages)
        try:
            messages, _dropped = sanitize_tool_call_pairing(messages)
        except Exception as exc:
            logger.warning(f"子任务落盘配对修复失败（agent_id={self.context.agent_id}）: {exc}")
        messages, media_refs = strip_media_for_persist(messages)
        try:
            from factory.agent_runtime.builtin_tools import collect_injected_media_keys
            live_keys = collect_injected_media_keys(messages)
        except Exception:
            live_keys = set()
        # 剥离掉的媒体 key 不再占去重名额（模型可重新读取）；白名单保留引用
        injected_refs = sorted(set(self.read_media_injected_refs) & set(live_keys))
        whitelist = sorted(set(self.task_media_references) | set(media_refs))
        usage_total: dict[str, Any] = copy.deepcopy(self._usage_total_base)
        try:
            current_usage: dict[str, Any] = {}
            self.usage_accumulator.merge_to(current_usage, _merge_usage_values)
            _merge_usage_values(usage_total, current_usage)
        except Exception as exc:
            logger.warning(f"子任务用量累计失败（agent_id={self.context.agent_id}）: {exc}")
        file_reads: dict[str, str] = {}
        access = getattr(self.context, "file_access", None)
        if access is not None and hasattr(access, "files"):
            try:
                with access.lock:
                    for path, entry in (access.files or {}).items():
                        content_hash = (entry or {}).get("reads", {}).get(self.context.agent_id)
                        if isinstance(path, str) and isinstance(content_hash, str):
                            file_reads[path] = content_hash
            except Exception as exc:
                logger.warning(f"子任务文件读指纹收集失败（agent_id={self.context.agent_id}）: {exc}")
        prior = self.context.resume_state if isinstance(self.context.resume_state, dict) else {}
        snapshots = copy.deepcopy(prior.get("snapshots_by_round") or {})
        created_round = prior.get("created_parent_round", self.context.parent_round_number)
        try:
            created_round = int(created_round)
        except (TypeError, ValueError):
            created_round = self.context.parent_round_number
        state = {
            "agent_id": self.context.agent_id,
            "session_id": self.context.session_id,
            "status": self._status,
            "created_at": prior.get("created_at") or self.started_at,
            "updated_at": now_str(),
            "created_parent_round": created_round,
            "saved_parent_round": self.context.parent_round_number,
            "invocation_count": int(prior.get("invocation_count") or 0) + 1,
            "messages": messages,
            "todo": copy.deepcopy(self.todo),
            "todo_touched": self._todo_touched,
            "rounds_total": self._rounds_total_base + self.rounds,
            "active_seconds_total": round(self._active_seconds_base + self.active_seconds(), 1),
            "usage_total": usage_total,
            "api_type": getattr(self, "_api_type", None),
            "source_key": self._last_source_key,
            "responses_seen_ids": list((self._responses_context or {}).get("seen_ids") or []),
            "active_provider_state": copy.deepcopy(self._active_provider_state),
            "task_media_references": whitelist,
            "read_media_injected_refs": injected_refs,
            "file_reads": file_reads,
        }
        snapshot = copy.deepcopy(state)
        snapshots[str(self.context.parent_round_number)] = snapshot
        state["snapshots_by_round"] = snapshots
        return state

    def _persist_state(self) -> None:
        """结束时写回可续跑状态；任何失败只告警，绝不影响本次结果交付。

        审批挂起时跳过：本次调用会被重试回放，现在落盘会被重试结束时覆盖，
        还会让累计计数双计（挂起前部分轮次既在 sidecar 基线里，又在回放计数里）。
        """
        try:
            if self.permission_runtime:
                from memory.permission_store import task
                if task(self.permission_runtime.id)["state"] == "suspended":
                    return
        except Exception:
            pass
        try:
            from memory.sub_agent_store import save_state
            save_state(self.context.session_id, self.context.agent_id, self._build_persisted_state())
        except Exception as exc:
            logger.warning(f"子任务状态落盘失败（agent_id={self.context.agent_id}），本次仍可交付但无法接续: {exc}")

    def begin_execution(self) -> None:
        if self._execution_started:
            return
        self._execution_started = True
        self._started_monotonic = time.monotonic() - self._restored_active_seconds
        if self.permission_runtime:
            budget = getattr(self.permission_runtime, "costs", None)
            if budget:
                budget.register_agent(self.context.agent_id)
            self._paused_baseline = self.permission_runtime.paused_time(self.context.agent_id)

    def active_seconds(self) -> float:
        if not self._execution_started:
            return self._restored_active_seconds
        paused = self.permission_runtime.paused_time(self.context.agent_id) if self.permission_runtime else 0
        return max(0.0, time.monotonic() - self._started_monotonic - max(0, paused - self._paused_baseline))

    async def _progress(self, activity: str, detail: str = "") -> None:
        if (activity, detail) == (self._activity, self._activity_detail):
            return
        self._activity, self._activity_detail = activity, detail
        await self._emit("progress", activity=activity, detail=detail, rounds=self.rounds,
                         elapsed_seconds=round(self.active_seconds(), 1))

    async def _heartbeat(self) -> None:
        while not self.done_emitted:
            await asyncio.sleep(5)
            if self.done_emitted:
                return
            activity = self._activity
            runtime = self.permission_runtime
            if runtime and self.context.agent_id in getattr(runtime, "agent_waits", {}):
                activity = "waiting_approval"
            elif runtime and getattr(runtime, "costs", None):
                from memory import task_cost_store
                if (task_cost_store.status(runtime.costs.id) or {}).get("state") == "paused":
                    activity = "waiting_budget"
            await self._emit("heartbeat", activity=activity, detail=self._activity_detail,
                             rounds=self.rounds, elapsed_seconds=round(self.active_seconds(), 1),
                             idle_seconds=round(time.monotonic() - self._last_activity, 1))

    def _visible_tool_definitions(self) -> list[dict[str, Any]]:
        """当前子任务可见的工具定义。

        vision=false（子任务模型不支持视觉）时剔除 read_media 定义——
        工具 schema 一旦出现在请求里，模型就会知道并可能调用；不看请求上下文
        直接拒绝的方式在这里行不通（拒绝也是模型「知道」的一种）。与父级
        「不支持视觉时不注入 read_media」同口径。
        """
        tools = list(self.context.tools)
        if self._vision_enabled is False:
            tools = [
                tool_def for tool_def in tools
                if _tool_definition_name(tool_def) != READ_MEDIA_NAME
            ]
        return self._todo_loop_guard.filter_tools(tools)

    # ----------------------------- 事件发射 -----------------------------
    async def _emit(self, phase: str, **fields: Any) -> None:
        if phase != "heartbeat":
            self._last_activity = time.monotonic()
        if phase == "notice" and fields.get("retry_kind"):
            await self._progress("retrying", str(fields.get("message") or ""))
        if self._permission_replaying and phase == "model_call":
            return
        if self.permission_runtime and phase == "done":
            from memory.permission_store import task
            if task(self.permission_runtime.id)["state"] == "suspended":
                return
        payload: dict[str, Any] = {
            "event": "sub_agent",
            "agent_id": self.context.agent_id,
            "parent_agent_id": self.context.parent_agent_id,
            "parent_tool_call_id": self.context.parent_tool_call_id,
            "agent_index": self.context.agent_index,
            "phase": phase,
            **fields,
        }
        try:
            await self.context.emit_event(payload)
        except Exception as exc:  # 事件发射失败不拖垮子任务
            logger.warning(f"sub_agent 事件发射失败"
                f"（agent_id={self.context.agent_id}, phase={phase}）: {exc}")

    def _record_file_history(self, raw_result: dict[str, Any]) -> None:
        from .file_history_result import record_result
        record_result(raw_result, self.context.session_id, "sub_agent.file_tool",
                      self.context.parent_round_number)

    async def _emit_start(self, *, queued: bool = False) -> None:
        if self.start_emitted:
            return
        self.start_emitted = True
        await self._emit(
            "start",
            task=self.context.task,
            todo=self.todo or None,
            tools=[
                name for name in self.context.tool_servers
                if not (self._vision_enabled is False and name == READ_MEDIA_NAME)
            ],
            rounds_limit=self.context.max_rounds,
            timeout_seconds=self.context.timeout_seconds,
            queued=queued,
            model=describe_sub_agent_model(),
            # 接续标识：前端据此显示“接续 · 第 N 次执行”，卡片仍按 parent_tool_call_id 独立成块
            resumed=bool(self._resumed_invocation),
            invocation=self._resumed_invocation or 1,
            resumed_status=self._resumed_status,
        )

    async def _emit_done(self, status: str, final_reply: str, error: str | None) -> None:
        if self.done_emitted:
            return
        self.done_emitted = True
        usage_total: dict[str, Any] = {}
        self.usage_accumulator.merge_to(usage_total, _merge_usage_values)
        await self._emit(
            "done",
            status=status,
            final_reply=final_reply,
            rounds=self.rounds,
            rounds_total=self._rounds_total_base + self.rounds,
            invocation=self._resumed_invocation or 1,
            usage_total=usage_total,
            error=error,
            ended_at=now_str(),
        )

    # ----------------------------- 模型调用 -----------------------------
    def _resolve_request_model_config(self) -> tuple[dict[str, Any] | None, dict[str, Any]]:
        """解析子任务模型配置（docs/sub_agent_v1.md §6.5 模型配置）。

        返回 (model_config | None, parameter)：
        - model_selection.sub_agent_model 已配置且模型仍存在、协议受支持
          （chat-completions / messages / responses）→ (该角色配置, sub_agent_model 角色参数)；
        - 未配置/配置失效/协议不符 → (None, chat_model 角色参数)：
          model_config=None 使 ChatLLM 走父级聊天模型解析链（ambient 会话
          覆盖已由 asyncio 任务上下文自动继承），子任务与父级共用同一模型；
        - 前端可按会话覆盖该角色（_meta.model_selection.sub_agent_model），
          本方法实时读取，每次模型调用都取最新配置。
        """
        try:
            selection = get_role_selection("sub_agent_model")
        except Exception:
            selection = {}
        provider = selection.get("ownership_name")
        model = selection.get("model_name")
        if provider and model:
            chat_config = get_model_config(str(provider), str(model))
            if chat_config is not None and supports_model(chat_config):
                try:
                    parameter = get_role_parameter("sub_agent_model") or {}
                except Exception:
                    parameter = {}
                # 子智能体角色的自定义请求头随配置注入（ChatLLM 构造 HTTP 时读取 _custom_headers）
                return inject_custom_headers_into_config(
                    chat_config, get_role_headers("sub_agent_model")
                ), parameter
            logger.warning(f"子智能体模型配置无效或协议不支持"
                f"（{provider} / {model}），子任务回退父级聊天模型")
        # 未配置：继承父级聊天模型的生成参数（模型本身由 ambient 覆盖链解析）
        try:
            parameter = get_role_parameter("chat_model") or {}
        except Exception:
            parameter = {}
        return None, parameter

    def _native_doc_types(self) -> list[str]:
        """子任务生效模型的原生文档能力（supportDocTypes 归一化列表）。

        口径与子任务模型解析一致：sub_agent_model 角色配置有效时取该模型，
        否则继承父级聊天模型（ambient 会话覆盖已由 asyncio 任务上下文继承）。
        解析失败返回空列表（read_document 走纯文本分页口径）。
        """
        try:
            model_config, _parameter = self._resolve_request_model_config()
            if model_config is None:
                from env_manager import require_default_chat_config

                model_config = require_default_chat_config()
            if not isinstance(model_config, dict):
                return []
            support = model_config.get("support_doc_types")
            return [str(item) for item in support] if isinstance(support, list) else []
        except Exception as exc:
            logger.warning(f"子任务 supportDocTypes 解析失败（按不支持处理）: {exc}")
            return []

    def _build_request(self, parameter: dict[str, Any]) -> ChatLLMRequest:
        """构造子任务请求：参数填充优先级 sub_agent_model.parameter > 内置默认。

        ChatLLMRequest 内置默认（temperature 0.7 / top_p 1.0 / presence_penalty
        2.0 / reasoning_effort medium / max_tokens 8192）与父级入口一致；角色
        parameter（分桶后的生效参数）按字段覆盖。非标准参数（enable_thinking
        等）走 extra_body。
        """
        if self._todo_touched:
            # 预置计划是任务输入；模型维护计划后，以真实工具结果替换旧输入快照。
            self.messages[:] = [m for m in self.messages if not m.get("_todo_initial_hint")]
        self._todo_context.sync(self.messages)
        self._todo_loop_guard.update_context(self.messages)
        request = ChatLLMRequest(
            messages=build_request_messages(copy_for_request(self.messages, api_type=getattr(self, "_api_type", None) if getattr(self, "_api_type", None) in {"messages", "responses"} else None)),
            # 按模型可见性过滤后的工具（vision=false 时不含 read_media，
            # 请求里不出现该 schema，模型就无从知道并调用）
            tools=self._visible_tool_definitions() or None,
            session_id=self.context.session_id,
            usage_role="sub_agent",
            usage_agent=self.context.agent_id,
            responses_context=self._responses_context,
        )
        request.responses_context = self._responses_context
        # 临时核对子智能体上游实际 assistant 消息时启用：
        # log_upstream_assistant_messages(
        #     ChatLLM._serialize_messages(request.messages),
        #     source=f"sub_agent:{self.context.agent_id}",
        # )
        if "temperature" in parameter:
            try:
                request.temperature = float(parameter["temperature"])
            except (TypeError, ValueError):
                pass
        if "top_p" in parameter:
            try:
                request.top_p = float(parameter["top_p"])
            except (TypeError, ValueError):
                pass
        if "presence_penalty" in parameter:
            try:
                request.presence_penalty = float(parameter["presence_penalty"])
            except (TypeError, ValueError):
                pass
        if "max_tokens" in parameter:
            try:
                request.max_tokens = int(parameter["max_tokens"])
            except (TypeError, ValueError):
                pass
        if "reasoning_effort" in parameter:
            request.reasoning_effort = str(parameter["reasoning_effort"] or request.reasoning_effort)
        extra_body = parameter.get("extra_body")
        if isinstance(extra_body, dict) and extra_body:
            request.extra_body = dict(extra_body)
        for key in ("thinking", "output_config", "stop_sequences", "max_output_tokens", "instructions", "reasoning", "text", "responses_mode"):
            if parameter.get(key) is not None:
                setattr(request, key, parameter[key])
        return request

    async def _model_call(self) -> dict[str, Any]:
        """一次流式模型调用；返回本轮聚合结果（正文/思考/工具调用/finish_reason）。"""
        if self._permission_resume:
            saved = self._permission_resume["messages"][-1]
            self._permission_resume = None
            self._permission_replaying = True
            return {"full_response": saved.get("content", ""), "full_reasoning": saved.get("reasoning_content", ""),
                    "tool_calls": saved.get("tool_calls", []), "provider_state": saved.get("provider_state"),
                    "finish_reason": "tool_calls", "stream_error": None, "non_retryable": False,
                    "tool_phase_timeout_hit": False, "stream_truncated": False, "text_tool_call_name": None}
        ctx = self.context
        full_response = ""
        self._live_content = ""
        full_reasoning = ""
        tool_calls: list[dict] = []
        finish_reason: str | None = None
        stream_error: Any = None
        non_retryable = False
        provider_state = None
        usage = self.usage_accumulator
        tool_call_stream_timeout = load_tool_call_stream_timeout()
        tool_phase_deadline: float | None = None
        tool_phase_timeout_hit = False
        # 上游提前断开检测（EOF 未收到 finish_reason，ChatLLM 补发标记帧）：
        # 截断续写重试——落盘部分内容 + 内部消息让子模型继续（与父循环同语义）
        stream_truncated = False
        text_buffer = TextToolCallBuffer()
        model_config, parameter = self._resolve_request_model_config()
        try:
            actual_config = model_config or require_default_chat_config()
        except Exception:
            actual_config = {}
        try:
            from chat.protocols.responses_store import source_key as _responses_source_key
            self._last_source_key = _responses_source_key(actual_config) if isinstance(actual_config, dict) else None
        except Exception:
            pass
        if self.permission_runtime:
            self.permission_runtime.bind_config(ctx.agent_id, {"model": actual_config, "servers": ctx.tool_servers, "tools": ctx.tools})
        self._api_type = normalize_api_type(actual_config.get("apiType"))
        self._is_messages = self._api_type == "messages"
        self._is_responses = self._api_type == "responses"
        if self._is_responses and self._responses_context is None:
            from .responses_context import start_turn
            self._responses_context = start_turn(self.messages, scope="sub_agent:" + ctx.agent_id, start_index=0)
        if self._is_responses:
            self._responses_context["stop_checker"] = lambda: ctx.stop_requested()
        request = self._build_request(parameter)
        request.wire_protocol = self._api_type
        request.protocol_config = actual_config
        if any(m.get("role") == "tool" for m in self.messages) or (self._is_responses and self._active_provider_state):
            from chat.protocols.responses_store import load_state
            previous_compaction = ((load_state(ctx.session_id, self._responses_context["scope"]).get("last_compaction") or {}).get("record_ref")
                                   if self._is_responses else None)
            async def emit_compaction(payload):
                if payload.get("phase") == "delta":
                    return
                if payload.get("phase") == "start":
                    await self._progress("compacting")
                await self._emit("notice", seq=self._seq,
                    message=payload.get("message") or (payload.get("warning") or {}).get("message") or
                        ("子任务上下文压缩：" + str(payload.get("phase") or "")),
                    context_compaction=payload)
            settings = replace(load_context_compaction_settings(),
                               input_window_override=resolve_config_max_input_tokens(actual_config, default=8192))
            result = await compact_active_round_context_if_needed(
                self.messages, request, settings=settings, event_emitter=emit_compaction)
            if result.triggered:
                self.messages = result.messages
                if self._is_responses:
                    from .responses_context import mark_baseline
                    mark_baseline(self._responses_context, self.messages)
                request = self._build_request(parameter)
                request.wire_protocol, request.protocol_config = self._api_type, actual_config
            if result.usage:
                usage.collect({"id": "sub_compact_" + uuid.uuid4().hex, "usage": result.usage})
            native = (load_state(ctx.session_id, self._responses_context["scope"]).get("last_compaction") or {}) if self._is_responses else {}
            if native.get("phase") == "done" and native.get("record_ref") != previous_compaction and native.get("usage"):
                values = native["usage"]
                usage.collect({"id": native["record_ref"], "usage": {
                    "prompt_tokens": values.get("input_tokens", 0),
                    "completion_tokens": values.get("output_tokens", 0),
                    "total_tokens": values.get("total_tokens", 0)}})
        estimated = estimate_send_context_tokens(self.messages, request.tools)
        window = resolve_config_max_input_tokens(actual_config, default=8192)
        if estimated > window:
            raise ValueError(f"子任务请求上下文预估 {estimated} tokens，超过模型窗口 {window}；"
                             "压缩后仍无法容纳任务、工具定义或附件，请精简任务或减少工具/附件后重新派发")
        await self._progress("model")
        sse_iter = ChatLLM.chat_completions(
            request=request,
            stream=True,
            stop_checker=lambda: ctx.stop_requested(),
            model_config=model_config,
        ).__aiter__()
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
                        tool_phase_timeout_hit = finish_reason is None
                        break
                    try:
                        sse_chunk = await asyncio.wait_for(sse_iter.__anext__(), timeout=remaining)
                    except asyncio.TimeoutError:
                        tool_phase_timeout_hit = finish_reason is None
                        break
                    except StopAsyncIteration:
                        break
                if tool_phase_deadline is not None and tool_call_stream_timeout > 0:
                    tool_phase_deadline = time.monotonic() + tool_call_stream_timeout
                event = parse_sse_event(sse_chunk)
                if event is None:
                    continue
                provider_state = event.pop("provider_state", None) or provider_state
                response_record = event.pop("response_record", None)
                if response_record:
                    await ctx.emit_event({**response_record, "agent_id": ctx.agent_id,
                                          "parent_tool_call_id": ctx.parent_tool_call_id})
                preview = event.pop("tool_call_preview", None)
                activity = event.pop("upstream_activity", False)
                if (preview or (activity and tool_phase_deadline is not None)) and tool_call_stream_timeout > 0:
                    tool_phase_deadline = time.monotonic() + tool_call_stream_timeout
                if preview or activity:
                    continue
                if event.get("context_window_exceeded"):
                    event["error"] = "Messages 模型上下文窗口已用尽，请压缩历史后重试"
                    event["non_retryable"] = True
                if event.get("refusal") and not full_response:
                    event["error"] = "Messages 模型拒绝了本次请求"
                    event["non_retryable"] = True
                if event.get("stream_truncated"):
                    # 上游提前断开（EOF 未收到 finish_reason）：置标记后跳出，
                    # 走下方"截断续写重试"路径，不按正常收尾处理
                    stream_truncated = True
                    break
                if event.get("done") or ctx.stop_requested():
                    break
                if event.get("error") is not None:
                    # 重试帧只提示进度（子任务无法向用户提示），不终止
                    if event.get("retrying"):
                        await self._progress("retrying", str(event.get("error") or "模型请求重试"))
                        if event.get("discard_tool_calls"):
                            tool_calls.clear()
                            finish_reason = None
                            tool_phase_deadline = None
                        continue
                    stream_error = event.get("error")
                    non_retryable = bool(event.get("non_retryable"))
                    break
                usage.collect(event)
                if event.get("finish_reason") is not None:
                    finish_reason = event["finish_reason"]
                    event = event.copy()
                    event.pop("finish_reason", None)
                content = event.get("content")
                reasoning_content = event.get("reasoning_content")
                if content or reasoning_content or event.get("tool_calls"):
                    await self._progress("model")
                tool_calls_delta = event.get("tool_calls")
                function_call_delta = event.get("function_call")
                if content:
                    full_response += content
                    visible = text_buffer.push(content)
                    # seq 与本轮 model_call/tool_* 对齐：前端按 seq 归位轮次，
                    # 避免 delta 先于 model_call 到达时轮次错位/重复分区
                    if visible:
                        self._live_content += visible
                        await self._emit("delta", content_delta=visible, seq=self._seq)
                if reasoning_content:
                    full_reasoning += reasoning_content
                    await self._emit("delta", reasoning_delta=reasoning_content, seq=self._seq)
                if tool_calls_delta:
                    merge_tool_call_delta(tool_calls, tool_calls_delta)
                    if tool_call_stream_timeout > 0:
                        tool_phase_deadline = time.monotonic() + tool_call_stream_timeout
                elif function_call_delta:
                    merge_function_call_delta(tool_calls, function_call_delta)
                    if tool_call_stream_timeout > 0:
                        tool_phase_deadline = time.monotonic() + tool_call_stream_timeout
        except asyncio.CancelledError:
            # delta 只推 SSE；取消当前模型调用时补落盘已产生的完整片段，
            # 以免刷新后看不到停止前的正文/思考（未完成工具调用不执行）。
            if self._live_content or full_reasoning:
                await self._emit(
                    "model_call", seq=self._seq, content=self._live_content,
                    reasoning_content=full_reasoning, tool_calls=[], finish_reason="cancelled",
                    model=describe_sub_agent_model(),
                )
            raise
        finally:
            try:
                await sse_iter.aclose()
            except Exception:
                pass
        held_content, text_call_name = text_buffer.finish()
        if held_content:
            self._live_content += held_content
            await self._emit("delta", content_delta=held_content, seq=self._seq)
        if text_call_name:
            full_response = ""  # 标记既不执行，也不作为子任务最终交付落盘。
        return {
            "full_response": full_response,
            "text_tool_call_name": text_call_name,
            "full_reasoning": full_reasoning,
            "tool_calls": tool_calls,
            "finish_reason": finish_reason,
            "stream_error": stream_error,
            "non_retryable": non_retryable,
            "provider_state": provider_state,
            "tool_phase_timeout_hit": tool_phase_timeout_hit,
            "stream_truncated": stream_truncated,
        }

    # ----------------------------- 工具执行 -----------------------------
    async def _execute_tool_round(self, tool_calls: list[dict]) -> list[dict[str, Any]]:
        """子任务自己的工具执行轮：内置拦截 + 文件工具 + MCP 线程池。

        返回与 chat_factory 统一结果流同构的 dict 列表
        （index/tool_call/tool_name/tool_args/result/error）。
        """
        ctx = self.context
        try:
            media_config, _ = self._resolve_request_model_config()
            media_config = media_config or require_default_chat_config()
        except Exception:
            media_config = {}
        if self.permission_runtime:
            # 配置指纹键带上父调用 ID：接续复用 agent_id 时各次调用的工具快照可能不同，
            # 裸 agent_id 会误报“模型或工具配置已变化”；同一次调用重试时键稳定，比对仍然有效。
            self.permission_runtime.bind_config(
                ctx.agent_id + ":" + (ctx.parent_tool_call_id or ""),
                {"model": media_config, "servers": ctx.tool_servers, "tools": ctx.tools})
        self.read_media_injected_refs = collect_injected_media_keys(limit_media_messages(self.messages, media_config)[0])
        self._responses_media_calls = {}
        known_tool_names = list(ctx.tool_servers.keys())
        normalized = tool_calls if getattr(self, "_is_messages", False) or getattr(self, "_is_responses", False) else normalize_tool_calls(tool_calls, known_tool_names)
        todo_blocked = self._todo_loop_guard.observe([
            tc.get("function", {}).get("name", "") for tc in normalized
        ])
        plan = prepare_tool_execution(normalized, known_tool_names)
        parsed_tools = [item for item in plan.parsed_tools if item[2] in ctx.tool_servers]
        permission_results = []
        if not self.permission_runtime:
            from .tool_validation import prepare_builtin_calls
            parsed_tools, permission_results = prepare_builtin_calls(parsed_tools)
        if self.permission_runtime:
            self.permission_runtime.save(ctx.agent_id, {
                "messages": self.messages, "rounds": self.rounds, "seq": self._seq,
                "parent_tool_call_id": ctx.parent_tool_call_id, "parent_round_number": ctx.parent_round_number,
                "todo": self.todo, "api_type": getattr(self, "_api_type", "chat-completions"),
                "active_seconds": self.active_seconds(),
                "usage": list(self.usage_accumulator._usage_by_id.values()),
                "responses_context": {key: value for key, value in (self._responses_context or {}).items() if key != "stop_checker"},
            })
            if getattr(self, "_is_responses", False) and self._active_provider_state:
                from chat.protocols.responses_store import tool_result as saved_tool_result
                from memory import permission_store
                for _, cached_call, _, _ in parsed_tools:
                    cached_result = saved_tool_result(ctx.session_id, self._active_provider_state, cached_call["id"])
                    if cached_result and not permission_store.execution(self.permission_runtime.id, ctx.agent_id, cached_call["id"]):
                        permission_store.completed(self.permission_runtime.id, ctx.agent_id, cached_call["id"], cached_result["content"])
            parsed_tools, permission_results = await self.permission_runtime.authorize(
                parsed_tools, ctx.tool_servers, ctx.tool_original_names, ctx.agent_id)
        blocked_tools = [item for item in plan.parsed_tools if item[2] not in ctx.tool_servers]
        results: list[dict[str, Any]] = list(permission_results)
        # 未授权工具：立即拒绝（不推送 tool_start）
        for idx, tc, tn, ta in blocked_tools:
            results.append({
                "index": idx,
                "tool_call": tc,
                "tool_name": tn,
                "tool_args": ta,
                "result": f"工具 {tn} 未在子任务工具列表中，禁止调用（子智能体不支持再派发子任务）",
                "error": "unauthorized_tool",
            })
        # over_task 结束信号（prepare_tool_execution 会把它从 parsed_tools 分离，
        # 不进入执行）：执行侧不实际执行，但必须为声明生成配对结果——否则
        # assistant 的 tool_calls 悬空（无配对 tool 结果），回放上游时被严格
        # 校验拒绝（400 空响应体）
        if plan.over_task_call:
            ot_index, ot_tc, ot_tn, ot_ta = plan.over_task_call
            results.append({
                "index": ot_index,
                "tool_call": ot_tc,
                "tool_name": ot_tn,
                "tool_args": ot_ta,
                "result": "子任务已由模型宣布结束（over_task）。",
                "error": None,
            })
        from .permission_runtime import DurableResults
        builtin_results = DurableResults(self.permission_runtime, ctx.agent_id, tuples=True)
        external_tools: list[tuple[int, dict, str, dict]] = []
        document_budget = document_output_token_budget(
            model_config=media_config, messages=self.messages, tools=self._visible_tool_definitions(),
            tool_count=len(parsed_tools))
        for idx, tc, tn, ta in parsed_tools:
            if ctx.stop_requested():
                raise asyncio.CancelledError()
            if self.permission_runtime:
                self.permission_runtime.begin_call(ctx.agent_id, tc["id"])
            await self._progress("tools", tn)
            await self._emit("tool_start", tool_call_id=tc.get("id", ""), function_name=tn, arguments=ta, seq=self._seq)
            if getattr(self, "_is_responses", False) and self._active_provider_state:
                from chat.protocols.responses_store import tool_result
                cached = tool_result(ctx.session_id, self._active_provider_state, tc.get("id"))
                if cached:
                    builtin_results.append((idx, tc, tn, ta, cached["content"]))
                    continue
            if tn == TODO_TOOL_NAME:
                if todo_blocked:
                    builtin_results.append((idx, tc, tn, ta, self._todo_loop_guard.rejection()))
                    continue
                prev_snapshot = list(self.todo)
                items, notices, error_reason = normalize_todo_items(
                    ta.get("todos") if isinstance(ta, dict) else None,
                    prev_items=prev_snapshot,
                )
                if items is None:
                    todo_result: dict[str, Any] = {"success": False, "error": error_reason or "todos 参数无效"}
                else:
                    unchanged = bool(prev_snapshot) and len(items) == len(prev_snapshot) and all(
                        item["content"] == prev.get("content") and item["status"] == prev.get("status")
                        for item, prev in zip(items, prev_snapshot)
                    )
                    if unchanged:
                        items = prev_snapshot  # 保留稳定 id，避免重复推送计划事件
                    self.todo = items
                    self._todo_touched = True
                    if not unchanged:
                        await self._emit("todo", todos=items)
                    done_count = sum(1 for item in items if item["status"] == "done")
                    in_progress_count = sum(1 for item in items if item["status"] == "in_progress")
                    pending_count = len(items) - done_count - in_progress_count
                    sub_plan_complete = bool(items) and done_count == len(items)
                    # 与父级 todo 结果同构：三态文案 + plan_complete 机器可读标记
                    if not items:
                        sub_message = "子任务计划已清空；请继续实际工作。"
                    elif sub_plan_complete:
                        sub_message = (
                            f"子任务规划全部完成（{done_count}/{len(items)} 项）："
                            "请汇总执行结果作为最终回复返回父智能体；"
                            "如无新的计划，无需再调用本工具"
                        )
                    elif not prev_snapshot:
                        sub_message = (
                            f"子任务计划已创建（共 {len(items)} 项，进行中 {in_progress_count} 项，"
                            f"待办 {pending_count} 项）：开始执行某步骤前将其设为 in_progress；"
                            "交付最终回复前须先将全部步骤标 done"
                        )
                    else:
                        sub_message = (
                            f"子任务计划已更新（共 {len(items)} 项，已完成 {done_count} 项，"
                            f"进行中 {in_progress_count} 项，待办 {pending_count} 项）；"
                            "交付最终回复前须先将剩余步骤全部标 done"
                        )
                    todo_result = {
                        "success": True,
                        "message": sub_message,
                        "plan_complete": sub_plan_complete,
                        "todos": items,
                    }
                    if unchanged:
                        todo_result["unchanged"] = True
                        todo_result["message"] = (
                            "子任务计划没有变化，无需重复提交；请执行实际工作或汇总结果。"
                        )
                    if notices:
                        todo_result["warnings"] = notices
                builtin_results.append((idx, tc, tn, ta, todo_result))
                continue
            if tn == SUB_AGENT_TOOL_NAME:
                builtin_results.append((idx, tc, tn, ta, {
                    "error": "子智能体不支持再派发子任务（V1 禁止嵌套），请自行完成或分步执行",
                }))
                continue
            if tn == READ_MEDIA_NAME:
                # 读取媒体（子任务版，与父循环 execute_read_media 同接口）：
                # 引用白名单 = 任务文本中的 media:// 引用（子任务上下文独立，
                # 没有其他来源）；数据本体由 runner 在工具结果统一处理后注入
                if not self._vision_enabled:
                    read_media_result: dict[str, Any] = {
                        "ok": False,
                        "error": READ_MEDIA_REJECTION_MESSAGE,
                        "loaded": [],
                        "skipped": [],
                        "injected_references": [],
                    }
                elif not self.task_media_references and any(
                    isinstance(item, str) and item.strip().startswith("media://")
                    for item in (ta.get("references") if isinstance(ta, dict) else None) or []
                ):
                    # 任务文本没有任何 media:// 引用：media:// 调用一律越界拒绝
                    #（execute_read_media 对空边界集合不做过滤是父级口径，这里
                    # 显式收紧，防越权读取会话其他媒体；本地/网络来源不受影响）
                    read_media_result = {
                        "ok": False,
                        "error": (
                            "任务文本中没有可读取的 media:// 引用"
                            "（read_media 仅支持父级派发任务文本中出现的引用）"
                        ),
                        "loaded": [],
                        "skipped": [],
                        "injected_references": [],
                    }
                else:
                    read_media_result = await run_sync_tool(execute_read_media,
                        ta,
                        ctx.session_id,
                        self.task_media_references,
                        already_injected=self.read_media_injected_refs,
                        media_limits=get_media_limits(media_config),
                        vision_enabled=self._vision_enabled,
                        api_type=getattr(self, "_api_type", None) if getattr(self, "_api_type", None) in {"messages", "responses"} else None,
                        loaded_parts=self._loaded_media_parts,
                    )
                if read_media_result.get("ok"):
                    for loaded in read_media_result.get("loaded") or []:
                        self._responses_media_calls[loaded.get("injected_key")] = tc.get("id")
                    self.read_media_injected_refs.update(
                        read_media_result.get("injected_references") or []
                    )
                    self.read_media_pending_parts.extend([
                        (
                            item["reference"],
                            item.get("quality"),
                            item.get("start_time"),
                            item.get("end_time"),
                            item["injected_key"],
                        )
                        for item in (read_media_result.get("loaded") or [])
                        if item.get("reference")
                    ])
                    if len(self.read_media_pending_parts) > 5:
                        evicted = self.read_media_pending_parts[:-5]
                        self.read_media_pending_parts = self.read_media_pending_parts[-5:]
                        self.read_media_injected_refs.difference_update(item[4] for item in evicted)
                        for item in evicted:
                            self._loaded_media_parts.pop(item[4], None)
                builtin_results.append((idx, tc, tn, ta, read_media_result))
                continue
            if tn == READ_DOCUMENT_NAME:
                # 按子任务模型对此文件扩展名的 supportDocTypes 决定 auto 模式；
                # 不依据 vision 标志。原生输入只进入下一次请求一次。
                read_document_result = await run_sync_tool(execute_read_document,
                    {**ta, "_max_chars": model_tool_output_char_budget(media_config), "_max_tokens": document_budget},
                    ctx.session_id, support_doc_types=self._native_doc_types(),
                )
                native_block = (
                    read_document_result.get("native")
                    if isinstance(read_document_result, dict) else None
                )
                if isinstance(native_block, dict) and native_block.get("part") is not None:
                    try:
                        native_size = int(native_block.get("size") or 0)
                    except (TypeError, ValueError):
                        native_size = 0
                    budget_error = native_doc_batch_limit_error(
                        len(self.native_doc_pending_parts),
                        self.native_doc_pending_bytes,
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
                            text_args = {**ta, "mode": fallback_mode, "_max_chars": model_tool_output_char_budget(media_config),
                                         "_max_tokens": document_budget}
                            read_document_result = await run_sync_tool(execute_read_document,
                                text_args, ctx.session_id,
                                support_doc_types=self._native_doc_types(),
                            )
                            if isinstance(read_document_result, dict) and not read_document_result.get("error"):
                                read_document_result["message"] = (
                                    str(read_document_result.get("message") or "")
                                    + f"；因原生文档批次预算限制，已回退解析文本：{budget_error}"
                                )
                    else:
                        part = dict(native_block["part"])
                        if getattr(self, "_is_responses", False):
                            part["_responses_call_id"] = tc.get("id")
                        self.native_doc_pending_parts.append(part)
                        self.native_doc_pending_bytes += native_size
                builtin_results.append((idx, tc, tn, ta, read_document_result))
                continue
            bounded_args = {**ta, "_max_chars": model_tool_output_char_budget(media_config),
                            "_default_shell": resolve_default_command_shell(ctx.session_id),
                            "_session_id": ctx.session_id, "_command_owner_agent": ctx.agent_id,
                            "_round_number": ctx.parent_round_number}
            file_tool_result = (await run_sync_tool(ctx.file_access.execute, ctx.agent_id, tn, bounded_args, try_execute_builtin_file_tool)
                                if ctx.file_access else await run_sync_tool(try_execute_builtin_file_tool, tn, bounded_args))
            if file_tool_result is not None:
                if isinstance(file_tool_result, dict) and file_tool_result.get("code") == "SUB_AGENT_FILE_CONFLICT":
                    self._file_conflicts.append(file_tool_result["path"])
                    await self._emit("notice", message=file_tool_result["error"],
                                     file_conflict={"path": file_tool_result["path"],
                                                    "agent_id": file_tool_result["conflicting_agent"]})
                builtin_results.append((idx, tc, tn, ta, file_tool_result))
                continue
            # 内置终端命令工具（run_command）：服务端本地执行；命令为同步阻塞
            # 调用（可能长达分钟级），经 asyncio.to_thread 放到工作线程执行，
            # 避免卡死子任务事件循环（与 MCP 工具走线程池的语义一致）
            if tn in COMMAND_TOOL_NAMES:
                command_result = await run_sync_tool(
                    try_execute_builtin_command_tool, tn, bounded_args)
                builtin_results.append((idx, tc, tn, ta, command_result))
                continue
            external_tools.append((idx, tc, tn, ta))
        for idx, tc, tn, ta, result in builtin_results:
            results.append({
                "index": idx, "tool_call": tc, "tool_name": tn,
                "tool_args": ta, "result": result, "error": None,
            })
        if external_tools:
            max_workers = max(1, min(3, len(external_tools)))
            mcp_results = await asyncio.to_thread(
                execute_tool_round,
                parsed_tools=external_tools,
                tool_mcp_servers=ctx.tool_servers,
                max_workers=max_workers,
                tool_original_names=ctx.tool_original_names,
                session_scope=f"sub_agent:{ctx.agent_id}",
            )
            results.extend(mcp_results)
        results.sort(key=lambda item: item["index"])
        return results

    # ----------------------------- 主循环 -----------------------------
    async def run(self) -> SubAgentResult:
        self.begin_execution()
        heartbeat = asyncio.create_task(self._heartbeat())
        try:
            return await self._run_inner()
        except asyncio.CancelledError:
            # 用户单独停止优先标记 stopped；超时取消仍标记 timeout。
            if self.context.user_stop_requested:
                status = "stopped"
            elif self.context.timeout_requested:
                status = "timeout"
            else:
                status = "stopped"
            self._status = status
            self._final_reply = self._build_progress_reply(status)
            try:
                await self._emit_done(status, self._final_reply, None)
            except Exception:
                pass
            raise
        except Exception as exc:
            self._status = "error"
            self._error = str(exc)
            self._final_reply = self._build_progress_reply("error", error=str(exc))
            try:
                await self._emit_done("error", self._final_reply, str(exc))
            except Exception:
                pass
            return self._make_result()
        finally:
            heartbeat.cancel()
            await asyncio.gather(heartbeat, return_exceptions=True)
            # 接续状态落盘（正常/错误/停止/超时/中断全覆盖；CancelledError 重抛前也会执行）
            self._persist_state()
            from util.mcp_client import close_persistent_mcp_clients
            await asyncio.to_thread(
                close_persistent_mcp_clients, f"sub_agent:{self.context.agent_id}"
            )

    async def _run_inner(self) -> SubAgentResult:
        ctx = self.context
        # 子任务视觉能力：以实际执行子任务的模型为准无条件解析——
        # sub_agent_model 独立子模型配置 > 父级口径（parent_vision_enabled）
        # > 保守支持。父级传入值只作为独立子模型未配置时的兜底，不能覆盖
        # 独立子模型的判定（否则会出现"父级支持但子模型不支持却看得到
        # read_media"的漏洞）
        self._vision_enabled = resolve_sub_agent_vision_enabled(
            self._vision_enabled if isinstance(self._vision_enabled, bool) else None
        )
        visible_tools = self._visible_tool_definitions()
        # 预检查：系统提示 + task + 工具定义 vs 模型窗口（超窗 → error 收尾，不走父级降级链）
        # 按"模型实际可见工具"估算（vision=false 时 read_media 已被剔除）
        model_config, _parameter = self._resolve_request_model_config()
        window = (
            resolve_config_max_input_tokens(model_config, default=8192)
            if model_config is not None
            else resolve_model_max_input_tokens(default=8192)
        )
        # 接续协议门控：按本次实际模型配置决定是否沿用恢复的远端链/原生回放
        # （模型或协议变了就剥离 provider_state、丢弃 seen_ids，回退纯本地重放）
        self._gate_resumed_protocol_state(model_config if isinstance(model_config, dict) else None)
        estimated = estimate_send_context_tokens(self.messages, visible_tools)
        if window > 0 and estimated > window and not any(m.get("role") == "tool" for m in self.messages):
            if self._resumed_invocation:
                # 接续历史 + 新 task 超窗：先压一次，压完仍超才报错——直接拒绝会逼
                # 父模型放弃接续（历史无法“精简 task”解决，只能压缩）。
                try:
                    probe = self._build_request(_parameter)
                    probe.wire_protocol, probe.protocol_config = getattr(self, "_api_type", None), model_config
                    pressed = await compact_active_round_context_if_needed(
                        self.messages, probe,
                        settings=replace(load_context_compaction_settings(), input_window_override=window))
                    if pressed.triggered:
                        self.messages = pressed.messages
                        if pressed.usage:
                            self.usage_accumulator.collect({"id": "sub_resume_compact_" + uuid.uuid4().hex, "usage": pressed.usage})
                        estimated = estimate_send_context_tokens(self.messages, visible_tools)
                except Exception as exc:
                    logger.warning(f"子任务接续预压缩失败（agent_id={ctx.agent_id}）: {exc}")
            if estimated > window:
                detail = (
                    f"子任务上下文预估 {estimated} tokens 超过模型窗口 {window}："
                    "任务描述过长或注入工具过多，请父智能体精简 task 后重新派发"
                )
                self._status = "error"
                self._error = detail
                self._final_reply = detail
                await self._emit_start()
                await self._emit_done("error", detail, detail)
                return self._make_result()
        await self._emit_start()
        compaction_settings = replace(load_context_compaction_settings(), input_window_override=window)
        oversized_threshold = resolve_oversized_result_token_threshold(compaction_settings)
        max_oversized_rejections = compaction_settings.max_oversized_rejections
        while True:
            # ---- 停止条件检查（每轮顶部）----
            if ctx.timeout_requested and not ctx.user_stop_requested:
                self._status = "timeout"
                self._final_reply = self._build_progress_reply("timeout")
                await self._emit_done("timeout", self._final_reply, None)
                return self._make_result()
            if ctx.stop_requested():
                self._status = "stopped"
                self._final_reply = self._build_progress_reply("stopped")
                await self._emit_done("stopped", self._final_reply, None)
                return self._make_result()
            if self._todo_loop_guard.exhausted:
                detail = self._todo_loop_guard.error_message
                self._status = "error"
                self._error = detail
                self._final_reply = self._build_progress_reply("error", error=detail)
                await self._emit_done("error", self._final_reply, detail)
                return self._make_result()
            elapsed = self.active_seconds()
            if ctx.timeout_seconds > 0 and elapsed >= ctx.timeout_seconds:
                self._status = "timeout"
                self._final_reply = self._build_progress_reply("timeout")
                await self._emit_done("timeout", self._final_reply, None)
                return self._make_result()
            if ctx.max_rounds > 0 and self.rounds >= ctx.max_rounds:
                self._status = "max_rounds"
                self._final_reply = self._build_progress_reply("max_rounds")
                await self._emit_done("max_rounds", self._final_reply, None)
                return self._make_result()
            self.rounds += 1
            self._seq += 1
            if ctx.max_rounds > 0 and self.rounds == ctx.max_rounds:
                self.messages.append({
                    "role": "user", "_internal": True,
                    "content": (
                        "这是本子任务允许的最后一次模型调用。请优先交付报告，"
                        "说明已完成工作、验证结果、未完成事项和下一步建议；"
                        "即使任务尚未完成也必须报告实际进展，不要声称全部完成。"
                    ),
                })
            call = await self._model_call()
            if call["stream_error"] is not None:
                stream_error_detail = f"子任务模型流式响应出错：{call['stream_error']}"
                # 断点续跑重试：已生成的部分内容进入 messages（内部消息不落盘），
                # 让子模型从已有进度继续——工具轨迹/todo 都在上下文中不丢失；
                # 0/负=不限制（仍受已启用的轮次/超时限制约束），耗尽才 error 收尾
                se_limit = self._retry_limits["stream_error_max_attempts"]
                if not call.get("non_retryable") and (se_limit <= 0 or self._stream_error_retries_used < se_limit):
                    self._stream_error_retries_used += 1
                    se_label = str(se_limit) if se_limit > 0 else "∞"
                    logger.warning(f"子任务模型调用失败，断点续跑重试 "
                        f"#{self._stream_error_retries_used}（上限 {se_label}）")
                    partial_message = {"role": "assistant"}
                    if call["full_response"]:
                        partial_message["content"] = call["full_response"]
                    if call["full_reasoning"]:
                        partial_message["reasoning_content"] = call["full_reasoning"]
                    if len(partial_message) > 1:
                        self.messages.append(partial_message)
                    self.messages.append({
                        "role": "user",
                        "content": (
                            f"刚才的模型调用失败（{stream_error_detail}），本次请求没有产生可用回复。"
                            "请基于已有进度继续任务；如任务已经完成，请直接给出最终回复。"
                        ),
                        "_internal": True,
                    })
                    await self._emit(
                        "notice",
                        message=(
                            f"模型调用失败，正在从断点续跑"
                            f"（第 {self._stream_error_retries_used} 次，上限 {se_label}）"
                        ),
                        retry_kind="stream_error",
                        seq=self._seq,
                    )
                    continue
                detail = stream_error_detail + (
                    f"（断点续跑重试 {self._stream_error_retries_used} 次后放弃）"
                    if self._stream_error_retries_used else ""
                )
                self._status = "error"
                self._error = detail
                self._final_reply = self._build_progress_reply("error", error=detail)
                await self._emit_done("error", self._final_reply, detail)
                return self._make_result()
            tool_calls = call["tool_calls"]
            full_response = call["full_response"]
            full_reasoning = call["full_reasoning"]
            text_call_name = call.get("text_tool_call_name")
            if text_call_name and not tool_calls:
                self._text_tool_call_retries += 1
                if self._text_tool_call_retries > 2:
                    detail = "模型连续输出文本形式的工具调用，无法执行；已停止本次子任务。"
                    self._status = "error"
                    self._error = detail
                    self._final_reply = self._build_progress_reply("error", error=detail)
                    await self._emit_done("error", self._final_reply, detail)
                    return self._make_result()
                self.messages.append({"role": "user", "_internal": True,
                                      "content": text_tool_call_reminder(text_call_name)})
                await self._emit("notice", message="模型输出了文本工具调用，正在要求其改用原生调用或正常答复。",
                                 retry_kind="text_tool_call", seq=self._seq)
                continue
            self._text_tool_call_retries = 0
            # 工具调用流式阶段超时且无可用调用：以内部消息反馈子模型重试
            if call["tool_phase_timeout_hit"] and not tool_calls:
                self.messages.append({
                    "role": "user",
                    "content": (
                        f"刚才的工具调用因上游服务超过 {int(load_tool_call_stream_timeout())} 秒"
                        "无输出而失败（接口卡死，参数可能不完整）。请重新发起工具调用或直接给出结论。"
                    ),
                    "_internal": True,
                })
                continue
            # 原生文档按需发送一次：模型完整响应后把旧部件替换为占位；截断、
            # length 续写或工具流超时保留原部件，避免重试时丢失模型输入。
            if (
                not call["stream_truncated"]
                and call["finish_reason"] != "length"
                and not call["tool_phase_timeout_hit"]
            ):
                retire_native_document_parts(self.messages)
            # 归一化工具调用（流式拼接异常修复）：与执行侧共用同一份列表，
            # 保证下面 assistant 声明的 id 与 _execute_tool_round 产出的结果
            # 一一配对——上游对声明/结果严格校验，任何"结果无声明"的孤儿或
            # "声明无结果"的悬空都会触发 400 空响应体（父循环同款契约）。
            normalized_tool_calls = tool_calls if getattr(self, "_is_messages", False) or getattr(self, "_is_responses", False) else normalize_tool_calls(
                tool_calls, list(ctx.tool_servers.keys())
            )
            # 构建带 tool_calls 的 assistant 消息。
            # 未知/未授权工具同样保留在声明里（与父循环一致）：执行侧会为
            # blocked 调用生成拒绝结果，若此处剔除就会形成孤儿结果 → 400。
            # 仅剔除连函数名都没有的结构损坏调用（执行侧同样跳过、不产生结果）。
            assistant_message: dict[str, Any] = {"role": "assistant"}
            if call.get("provider_state"):
                assistant_message["provider_state"] = call["provider_state"]
            if full_response:
                assistant_message["content"] = full_response
            if full_reasoning:
                assistant_message["reasoning_content"] = full_reasoning
            formatted_tool_calls = []
            for tc in normalized_tool_calls:
                function_info = tc.get("function") or {}
                tool_name = function_info.get("name")
                if not tool_name:
                    continue
                formatted_tool_calls.append({
                    "id": tc.get("id", ""),
                    "type": tc.get("type", "function"),
                    "function": {
                        "name": function_info.get("name", ""),
                        "arguments": function_info.get("arguments", "{}"),
                    },
                })
            # 无工具调用：任务收尾
            if not formatted_tool_calls:
                # 上游提前断开（EOF 未收到 finish_reason）：与 token 截断同语义，
                # 以内部消息让子模型继续（受 max_rounds 约束，不会无限重试）。
                # 此前该场景与正常收尾不可区分——空正文被包装为"思考摘要"静默
                # 结束（done），真实回答丢失
                if call["stream_truncated"]:
                    partial_message = {"role": "assistant"}
                    if full_response:
                        partial_message["content"] = full_response
                    if full_reasoning:
                        partial_message["reasoning_content"] = full_reasoning
                    if len(partial_message) > 1:
                        self.messages.append(partial_message)
                    self.messages.append({
                        "role": "user",
                        "content": (
                            "上一次回复因连接中断被截断，你已输出的内容可能不完整。"
                            "请从中断处继续完成回答（如结论已完整，请重述一次完整结论）。"
                        ),
                        "_internal": True,
                    })
                    stream_truncated = False
                    continue
                if call["finish_reason"] == "length":
                    # 截断续写：落盘已生成内容 + 内部"请继续"消息（同父循环语义）
                    partial_message = {"role": "assistant"}
                    if full_response:
                        partial_message["content"] = full_response
                    if full_reasoning:
                        partial_message["reasoning_content"] = full_reasoning
                    if len(partial_message) > 1:
                        self.messages.append(partial_message)
                    self.messages.append({
                        "role": "user",
                        "content": "你的回答因为长度限制被截断了，请继续完成。",
                        "_internal": True,
                    })
                    continue
                if call["tool_phase_timeout_hit"]:
                    self.messages.append({
                        "role": "user",
                        "content": (
                            "工具调用在输出过程中超时被中止（参数可能不完整），本次已放弃；"
                            "请重新发起工具调用或直接给出结论。"
                        ),
                        "_internal": True,
                    })
                    continue
                # ---- 交付保障（子任务限定；父级循环无此机制）----
                # 优先级：todo 未完成提醒 > 自动收官 > 空收尾重试 > 接受收尾。
                # todo 提醒只对「模型创建/更新过的计划」生效（它知情、做出过
                # 承诺）；父级预置但从未被触碰的计划是隐藏状态，不拦截有效
                # 交付——否则模型完成工作后仍会被迫补计划再重复交付一遍。
                # 提醒额度仅在执行其他工具后重置；额度耗尽仍直出交付则自动
                # 收官（剩余项标 done，轨迹留痕），不再无限打回；0=关闭提醒
                # 直接放行（计划保持原状），负数=无限提醒直到模型亲口收官。
                # 空收尾/提醒都以内部消息推进，消耗 rounds，受已启用的
                # 轮次/超时限制约束。
                pending_todo = [
                    item for item in self.todo
                    if isinstance(item, dict) and item.get("status") in ("pending", "in_progress")
                ]
                tr_limit = self._retry_limits["todo_remind_max"]
                if pending_todo and self._todo_touched and not self._todo_loop_guard.suspended:
                    if tr_limit < 0 or self._todo_remind_used < tr_limit:
                        self._todo_remind_used += 1
                        tr_label = str(tr_limit) if tr_limit > 0 else "∞"
                        logger.warning(f"子任务收尾但 todo 仍有 {len(pending_todo)} 项未完成，"
                            f"提醒继续 #{self._todo_remind_used}（上限 {tr_label}）")
                        partial_message = {"role": "assistant"}
                        if full_response:
                            partial_message["content"] = full_response
                        if full_reasoning:
                            partial_message["reasoning_content"] = full_reasoning
                        if len(partial_message) > 1:
                            self.messages.append(partial_message)
                        self.messages.append({
                            "role": "user",
                            "content": (
                                f"你准备结束子任务，但计划中仍有 {len(pending_todo)} 项未完成"
                                "（pending/in_progress）。请继续调用工具完成它们；"
                                "如相关步骤实际已完成或无需执行，请先用 todo 工具更新计划"
                                "（标记 done 或说明原因），然后再给出最终回复。"
                            ),
                            "_internal": True,
                        })
                        await self._emit(
                            "notice",
                            message=(
                                f"todo 计划仍有 {len(pending_todo)} 项未完成，"
                                f"已提醒子模型继续（第 {self._todo_remind_used} 次，上限 {tr_label}）"
                            ),
                            retry_kind="todo_remind",
                            seq=self._seq,
                        )
                        # D：暂存本次交付正文（非空才存），供提醒后空收口复用
                        if full_response and full_response.strip():
                            self._remind_stash = full_response
                        continue
                    if tr_limit > 0:
                        # C：提醒额度耗尽仍直出交付 → 自动收官：剩余项标 done，
                        # 落一条 todo 事件 + notice（auto_completed 留痕，前端轨迹可见）。
                        auto_ids = []
                        for item in pending_todo:
                            item["status"] = "done"
                            auto_ids.append(item.get("id"))
                        logger.warning(f"子任务 todo 提醒额度耗尽（{tr_limit} 次）仍未收官，"
                            f"自动标 done {len(auto_ids)} 项收尾")
                        await self._emit("todo", todos=self.todo, auto_completed=True)
                        await self._emit(
                            "notice",
                            message=(
                                f"todo 提醒额度耗尽（{tr_limit} 次），剩余"
                                f" {len(auto_ids)} 项已自动标 done 收官"
                            ),
                            retry_kind="todo_auto_done",
                            seq=self._seq,
                        )
                    # tr_limit == 0：提醒关闭，沿旧语义直接放行（计划保持原状）
                final_reply = full_response.strip()
                # D：收口输出为空、但提醒前有过有效交付且其后无实质新工作
                # （暂存仍有效）→ 复用暂存收尾，免掉空收尾重试循环。
                if not final_reply and self._remind_stash:
                    final_reply = self._remind_stash.strip()
                    self._remind_stash = None
                if not final_reply:
                    # 空收尾重试：正文为空（含"仅思考输出"场景）不算有效交付——
                    # 注入内部消息让子模型再次交付；额度耗尽后按 error 收尾，
                    # 不再伪装成 done+占位文本（父级可据此重派或换路径）
                    fr_limit = self._retry_limits["final_reply_max_attempts"]
                    if fr_limit <= 0 or self._final_reply_retries_used < fr_limit:
                        self._final_reply_retries_used += 1
                        fr_label = str(fr_limit) if fr_limit > 0 else "∞"
                        logger.warning(f"子任务最终回复为空，空收尾重试 "
                            f"#{self._final_reply_retries_used}（上限 {fr_label}）")
                        if full_reasoning:
                            self.messages.append({
                                "role": "assistant",
                                "reasoning_content": full_reasoning,
                            })
                        self.messages.append({
                            "role": "user",
                            "content": (
                                "你上一轮没有输出任何最终回复内容。请基于已完成的工作"
                                "直接输出最终回复（结论/结果/遗留问题）；"
                                "如任务确实无法完成，请说明原因。"
                            ),
                            "_internal": True,
                        })
                        await self._emit(
                            "notice",
                            message=(
                                "子任务最终回复为空，已要求重新交付"
                                f"（第 {self._final_reply_retries_used} 次，上限 {fr_label}）"
                            ),
                            retry_kind="final_reply",
                            seq=self._seq,
                        )
                        continue
                    detail = (
                        f"子任务最终回复为空（空收尾重试 {self._final_reply_retries_used} 次后放弃）"
                        if self._final_reply_retries_used
                        else "子任务最终回复为空（空收尾重试已配置为关闭）"
                    )
                    self._status = "error"
                    self._error = detail
                    self._final_reply = self._build_progress_reply("error", error=detail)
                    await self._emit_done("error", self._final_reply, detail)
                    return self._make_result()
                self.messages.append(
                    assistant_message if full_response else {"role": "assistant", "content": final_reply}
                )
                self._status = "done"
                self._final_reply = final_reply
                await self._emit_done("done", final_reply, None)
                return self._make_result()
            assistant_message["tool_calls"] = formatted_tool_calls
            self.messages.append(assistant_message)
            # 落盘本轮模型调用（思考/正文/工具调用轨迹，docs §7.1 model_call）
            await self._emit(
                "model_call",
                seq=self._seq,
                reasoning_content=full_reasoning or None,
                content=assistant_message.get("content"),
                tool_calls=formatted_tool_calls,
                provider_state=call.get("provider_state"),
                model=describe_sub_agent_model(),
            )
            # 工具执行（传入与声明同一份归一化列表，保证 id 一一配对）
            for native_call in normalized_tool_calls:
                native_store.tool_started(ctx.session_id, call.get("provider_state"), native_call["id"])
            self._active_provider_state = call.get("provider_state")
            tool_results = await self._execute_tool_round(normalized_tool_calls)
            self._permission_replaying = False
            if not tool_results:
                self.messages.append({
                    "role": "user",
                    "content": "上一轮没有可执行的工具调用，请重新发起或直接给出结论。",
                    "_internal": True,
                })
                continue
            for tool_result in tool_results:
                tool_call = tool_result["tool_call"]
                tool_call_id = tool_call.get("id", "")
                tool_name = tool_result["tool_name"]
                tool_args = tool_result["tool_args"]
                arguments_text = (
                    tool_args if isinstance(tool_args, str)
                    else json.dumps(tool_args, ensure_ascii=False)
                )
                raw_file_result = tool_result["result"]
                if isinstance(raw_file_result, dict) and "_file_history" in raw_file_result and not tool_result.get("_permission_cached"):
                    await asyncio.to_thread(self._record_file_history, raw_file_result)
                ret = _format_result_text(tool_result["result"])
                if self.permission_runtime:
                    self.permission_runtime.finish_call(ctx.agent_id, tool_call_id, tool_result["result"])
                # 超大结果拒绝：替换为反馈文案，引导子模型重新规划
                if (
                    oversized_threshold > 0
                    and estimate_text_tokens(ret) > oversized_threshold
                ):
                    self._consecutive_oversized += 1
                    estimated_tokens = estimate_text_tokens(ret)
                    feedback = build_oversized_tool_feedback(
                        tool_name, estimated_tokens, oversized_threshold, result_text=ret
                    )
                    await self._emit(
                        "tool_result",
                        tool_call_id=tool_call_id,
                        tool_name=tool_name,
                        arguments=arguments_text,
                        result=feedback,
                        result_preview=make_oversized_result_preview(ret),
                        oversized=True,
                        oversized_estimated_tokens=estimated_tokens,
                        seq=self._seq,
                    )
                    native_store.tool_completed(ctx.session_id, call.get("provider_state"), tool_call_id, feedback, True)
                    self.messages.append({
                        "role": "tool",
                        "tool_is_error": True,
                        "tool_call_id": tool_call_id,
                        "content": feedback,
                        "_tool_name": tool_name,
                        "_oversized": True,
                    })
                    if self._consecutive_oversized >= max_oversized_rejections:
                        detail = (
                            f"子任务连续 {self._consecutive_oversized} 次返回超大工具结果，已终止"
                        )
                        self._status = "error"
                        self._error = detail
                        self._final_reply = self._build_progress_reply("error", error=detail)
                        await self._emit_done("error", self._final_reply, detail)
                        return self._make_result()
                    continue
                self._consecutive_oversized = 0
                # 内置文件工具的展示用 diff：随 tool_result 事件分发（JSONL+SSE），
                # 模型上下文中的剥离已在 _format_result_text 完成
                sub_raw_result = tool_result["result"]
                if tool_result.get("_permission_cached") and isinstance(sub_raw_result, dict):
                    if tool_name == READ_MEDIA_NAME and sub_raw_result.get("ok"):
                        loaded = sub_raw_result.get("loaded") or []
                        self.read_media_pending_parts.extend((item["reference"], item.get("quality"), item.get("start_time"), item.get("end_time"), item["injected_key"]) for item in loaded if item.get("reference"))
                        self.read_media_injected_refs.update(sub_raw_result.get("injected_references") or [])
                    if tool_name == READ_DOCUMENT_NAME and isinstance(sub_raw_result.get("native"), dict) and sub_raw_result["native"].get("part"):
                        self.native_doc_pending_parts.append(sub_raw_result["native"]["part"])
                    if tool_name == TODO_TOOL_NAME and isinstance(sub_raw_result.get("todos"), list):
                        self.todo = sub_raw_result["todos"]
                sub_file_diff = (
                    sub_raw_result.get("_file_diff") if isinstance(sub_raw_result, dict) else None
                )
                _sub_resync = (
                    sub_raw_result.get("_file_history_resync") if isinstance(sub_raw_result, dict) else None
                )
                _sub_touched = bool(
                    isinstance(_sub_resync, dict) and (_sub_resync.get("recorded") or 0) > 0
                )
                await self._emit(
                    "tool_result",
                    tool_call_id=tool_call_id,
                    tool_name=tool_name,
                    arguments=arguments_text,
                    result=ret,
                    oversized=False,
                    **({"file_diff": sub_file_diff} if sub_file_diff else {}),
                    **({"file_history_touched": True} if _sub_touched else {}),
                    seq=self._seq,
                )
                tool_is_error = bool(tool_result.get("error") or (isinstance(sub_raw_result, dict) and sub_raw_result.get("error")))
                native_store.tool_completed(ctx.session_id, call.get("provider_state"), tool_call_id, ret, tool_is_error)
                self.messages.append({
                    "role": "tool",
                    "tool_is_error": tool_is_error,
                    "tool_call_id": tool_call_id,
                    "content": ret,
                    "_tool_name": tool_name,
                })
            # 只更新计划不算执行工作，不能借此无限刷新收尾提醒额度。
            if any(r.get("tool_name") != TODO_TOOL_NAME and not r.get("error")
                   and not (isinstance(r.get("result"), dict) and r["result"].get("error"))
                   for r in tool_results):
                self._todo_remind_used = 0
                # D：有实质新工作，提醒前暂存的交付已过时，失效
                self._remind_stash = None
            # read_media 数据注入（子任务版）：按坐标现场加载媒体 base64 部件，
            # 作为 user 消息追加进 messages（仅内存，不落盘——任务文本里的
            # media:// 引用即子任务媒体台账）。加载失败的坐标以占位文本告知
            # 子模型，避免静默丢失
            if self.read_media_pending_parts:
                # 视频一次性消费：与父级注入同口径——先回收旧 video 部件，
                # 同批多视频仅第一个带画面数据（供应商单请求仅 1 个视频）
                retire_prior_video_parts(self.messages)
                loaded_infos = []
                for reference, quality, start_time, end_time, _key in self.read_media_pending_parts:
                    info = self._loaded_media_parts.pop(_key, None)
                    if info is None:
                        info = await run_sync_tool(load_any_media_model_part,
                            ctx.session_id, reference, quality=quality,
                            start_time=start_time, end_time=end_time,
                            **({"api_type": self._api_type} if getattr(self, "_api_type", None) in {"messages", "responses"} else {}),
                        )
                    loaded_infos.append((_key, reference, info))
                # 组装（含 caption 配键、responses 回放归属）与单批视频配额裁剪走共用
                # helper，与主任务注入同口径；retained_keys 与最终部件逐项对齐。
                media_parts, media_keys = assemble_injected_media_parts(
                    loaded_infos,
                    responses_calls=self._responses_media_calls if getattr(self, "_is_responses", False) else None,
                )
                retained_keys = [
                    key if isinstance(part, dict) and part.get("type") in {"image_url", "input_audio"} else None
                    for key, part in zip(media_keys, media_parts)
                ]
                self.messages.append({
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
                })
                self.read_media_pending_parts = []
                self._loaded_media_parts.clear()
            # read_document 原生文档注入（子任务版）：部件只作为下一次请求的
            # user 消息内容（仅内存、不落盘）；完整响应后已转为文本占位。
            if self.native_doc_pending_parts:
                retire_native_document_parts(self.messages)
                self.messages.append({
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                "以下是你刚才调用 read_document 读取的文档内容"
                                "（原生文档，按文件名顺序排列）："
                            ),
                        },
                        *self.native_doc_pending_parts,
                    ],
                    "_internal": True,
                })
                self.native_doc_pending_parts = []
                self.native_doc_pending_bytes = 0
            # 循环继续：下一轮模型调用（顶部已检查停止条件）

    # ----------------------------- 收尾辅助 -----------------------------
    def _build_progress_reply(self, status: str, error: str | None = None) -> str:
        """非正常收尾时返回给父级的"进展 + 未完成原因"说明。"""
        last_text = self._live_content.strip()
        for message in reversed(self.messages):
            if last_text:
                break
            if isinstance(message, dict) and message.get("role") == "assistant":
                content = message.get("content")
                if isinstance(content, str) and content.strip():
                    last_text = content.strip()
                    break
        reason_map = {
            "timeout": "子任务执行超时，被强制中止",
            "stopped": "用户已单独停止本子任务" if self.context.user_stop_requested else "父级任务已停止，子任务被中止",
            "max_rounds": f"子任务达到轮次上限（{self.context.max_rounds} 轮）仍未完成",
            "error": "子任务执行出错",
        }
        parts = [f"子任务未完成：{reason_map.get(status, status)}。"]
        parts.append(f"已执行 {self.rounds} 次模型调用。")
        if error:
            parts.append(f"错误信息：{error}")
        pending_todo = [
            item for item in self.todo
            if isinstance(item, dict) and item.get("status") in ("pending", "in_progress")
        ]
        if pending_todo:
            parts.append(
                f"计划进度：共 {len(self.todo)} 项，其中 {len(pending_todo)} 项未完成"
                "（pending/in_progress）；"
                + "；".join(str(item.get("content") or item.get("id") or "?") for item in pending_todo)
            )
        elif self.todo:
            parts.append(f"计划进度：{len(self.todo)} 项全部标记完成")
        if last_text:
            preview = last_text[:1500]
            parts.append(f"已完成进展（最后一段正文）：{preview}")
        recent_tools = []
        for message in reversed(self.messages):
            if isinstance(message, dict) and message.get("role") == "tool":
                recent_tools.append(str(message.get("content") or "")[:500])
                if len(recent_tools) >= 3:
                    break
        if recent_tools:
            parts.append("最近工具执行反馈（供核对实际进展）：\n" + "\n".join(reversed(recent_tools)))
        parts.append("请父智能体基于以上进展决定：传本次 sub_agent_id 接续子任务、另派新任务、换路径，或直接向用户说明。")
        return "\n".join(parts)

    def _make_result(self) -> SubAgentResult:
        final_reply = self._final_reply or self._build_progress_reply(self._status, self._error)
        if self._file_conflicts:
            final_reply += "\n\n文件协作提示：曾拒绝基于旧版本的并行修改；涉及 " + "、".join(dict.fromkeys(self._file_conflicts))
        # 最终回复长度保护：截断 + 尾注（完整轨迹始终在 JSONL 块内）
        limit = self.context.reply_max_chars
        if limit > 0 and len(final_reply) > limit:
            final_reply = (
                final_reply[:limit]
                + "\n\n（最终回复过长已截断，完整轨迹见子任务事件块）"
            )
        token_budget = self.context.reply_token_budget
        if token_budget > 0 and estimate_text_tokens(final_reply) > token_budget:
            note = "\n\n（报告按父模型上下文预算截取；完整结果保存在子任务事件中。）"
            original = final_reply
            length = len(original)
            while estimate_text_tokens(final_reply) > token_budget and length > 32:
                length = int(length * 0.75)
                head = max(1, length * 3 // 4)
                tail = max(1, length - head)
                final_reply = original[:head] + "\n…\n" + original[-tail:] + note
        usage_total: dict[str, Any] = {}
        self.usage_accumulator.merge_to(usage_total, _merge_usage_values)
        return SubAgentResult(
            agent_id=self.context.agent_id,
            parent_tool_call_id=self.context.parent_tool_call_id,
            status=self._status,
            final_reply=final_reply,
            rounds=self.rounds,
            usage_total=usage_total,
            error=self._error,
        )


# ---------------------------------------------------------------------------
# 并发编排（父循环入口）
# ---------------------------------------------------------------------------
_active_sub_agents: dict[tuple[str, str], tuple[SubAgentContext, asyncio.Task]] = {}


def sub_agent_result_footer(agent_id: str, status: str, rounds: int, invocation: int) -> str:
    """父模型可见的结果脚注：暴露接续身份 + 教接续写法（截断后追加，必达）。"""
    return (
        f"\n\n[sub_agent_id={agent_id} | status={status} | rounds={rounds} | invocation={invocation}]"
        f"\n如需基于本次工作继续：sub_agent(agent_id=\"{agent_id}\", task=\"增量目标\")"
    )


def _checkpoint_result_key(context: SubAgentContext) -> str:
    """审批任务内已完成子任务的结果缓存键：必须带上父调用 ID。

    同一父任务内接续复用 agent_id 时，裸 agent_id 键会被后一次调用覆盖，
    任务重试回放会把第 N 次的结果错配给第 1 次调用。父调用 ID 在重试回放中
    稳定不变，命名空间化后既防串扰又不影响回放命中。
    """
    return "result:" + context.agent_id + ":" + (context.parent_tool_call_id or "")


def request_sub_agent_stop(session_id: str, agent_id: str) -> bool:
    """在生成任务所属事件循环中停止单个子任务，不取消批次/父任务。"""
    active = _active_sub_agents.get((session_id, agent_id))
    if active is None or active[1].done():
        return False
    context, task = active
    if not context.user_stop_requested:
        context.user_stop_requested = True
        context.cancel_token.set()
        task.cancel()
    return True


async def run_sub_agent_batch(
    contexts: list[SubAgentContext],
) -> list[dict[str, Any]]:
    """并发执行一批子任务；返回可直接汇入父级 tool_results 的结果 dict 列表。

    - 每个子任务一个 asyncio.Task，受 SUB_AGENT_MAX_CONCURRENT 信号量限流；
    - 每个子任务使用有效执行时间监控：超时 → 任务被取消 → Runner 的
      CancelledError 处理器补写 done(timeout)；Runner 卡死时由本函数兜底
      补写（runner.done_emitted 防重复）；
    - 子任务失败不影响兄弟任务与父任务：异常转错误结果文本；
    - 父级停止时本调用与父循环一起被取消：每个子任务的 run() 内部先补写
      done(stopped) 再上抛 CancelledError（except Exception 不捕获
      BaseException，不会吞掉取消信号）。
    """
    if not contexts:
        return []
    limits = load_sub_agent_limits()
    semaphore = asyncio.Semaphore(limits["max_concurrent"])
    from .sub_agent_files import SubAgentFileAccess
    local_file_access = SubAgentFileAccess()
    for context in contexts:
        if context.file_access is not None:
            continue
        runtime = context.permission_runtime
        if runtime:
            if not getattr(runtime, "sub_agent_files", None):
                from memory.permission_store import load_checkpoint
                runtime.sub_agent_files = SubAgentFileAccess(
                    load_checkpoint(runtime.id, "sub_agent_files"),
                    save=lambda snapshot, runtime=runtime: runtime.save("sub_agent_files", snapshot),
                )
            context.file_access = runtime.sub_agent_files
        else:
            context.file_access = local_file_access

    async def _run_one(context: SubAgentContext) -> dict[str, Any]:
        if context.permission_runtime:
            from memory.permission_store import load_checkpoint
            completed_child = load_checkpoint(context.permission_runtime.id, _checkpoint_result_key(context))
            if completed_child:
                return completed_child
        runner = SubAgentRunner(context)
        key = (context.session_id, context.agent_id)
        registered = (context, asyncio.current_task())
        _active_sub_agents[key] = registered
        tool_call = {
            "id": context.parent_tool_call_id,
            "type": "function",
            "function": {
                "name": SUB_AGENT_TOOL_NAME,
                "arguments": json.dumps(
                    {"task": context.task, **({"agent_id": context.agent_id} if context.is_resume else {})},
                    ensure_ascii=False),
            },
        }
        async def execute():
            timeout = context.timeout_seconds
            queued = semaphore.locked()
            # 排队任务也先创建可控制的块，不必等获得并发名额才显示停止按钮。
            await runner._emit_start(queued=queued)
            async with semaphore:
                runner.begin_execution()
                if queued:
                    await runner._emit("notice", message="排队结束，子任务开始执行", queued=False)
                if timeout > 0:
                    try:
                        from factory.agent_runtime.permission_runtime import run_with_active_timeout
                        result = await run_with_active_timeout(runner, timeout)
                    except asyncio.TimeoutError:
                        # 硬兜底：Runner 卡死时其 CancelledError 处理器可能没能
                        # 完成 done 发射，这里补写（done_emitted 防重复）
                        context.cancel_token.set()
                        fallback_reply = (
                            "子任务执行超时，被强制中止；未产出可用最终回复，"
                            "请父智能体精简任务后重派或换路径。"
                        )
                        await runner._emit_done("timeout", fallback_reply, "sub_agent timeout")
                        result = SubAgentResult(
                            agent_id=context.agent_id,
                            parent_tool_call_id=context.parent_tool_call_id,
                            status="timeout",
                            final_reply=runner._final_reply or fallback_reply,
                            rounds=runner.rounds,
                            usage_total=_collect_usage(runner.usage_accumulator),
                            error="sub_agent timeout",
                        )
                else:
                    result = await runner.run()
            return result

        try:
            try:
                result = await execute()
            except asyncio.CancelledError:
                runner._status = "stopped"
                runner._final_reply = runner._build_progress_reply("stopped")
                if not runner.done_emitted:
                    if runner.rounds == 0:
                        await runner._emit_start()
                    await runner._emit_done("stopped", runner._final_reply, None)
                # 排队时取消也要收尾；单独停止只结束本子任务。
                if not context.user_stop_requested or context.stop_checker():
                    raise
                result = runner._make_result()
            logger.info(f"子任务完成（agent_id={result.agent_id}, status={result.status}, "
                f"rounds={result.rounds}）")
            invocation = getattr(runner, "_resumed_invocation", 0) or 1
            rounds_total = getattr(runner, "_rounds_total_base", 0) + result.rounds
            output = {
                "index": context.parent_tool_index,
                "tool_call": tool_call,
                "tool_name": SUB_AGENT_TOOL_NAME,
                "tool_args": {"task": context.task, **({"agent_id": context.agent_id} if context.is_resume else {})},
                "result": result.final_reply + sub_agent_result_footer(
                    result.agent_id, result.status, result.rounds, invocation),
                "error": None,
                "_sub_agent": {
                    "agent_id": result.agent_id,
                    "status": result.status,
                    "rounds": result.rounds,
                    "rounds_total": rounds_total,
                    "invocation": invocation,
                    "resumed": bool(getattr(runner, "_resumed_invocation", 0)),
                    "usage_total": result.usage_total,
                },
            }
            if context.permission_runtime:
                await context.permission_runtime.retire_agent(context.agent_id)
                context.permission_runtime.save(_checkpoint_result_key(context), output)
            return output
        except Exception as exc:  # 子任务异常不外溢（CancelledError 为 BaseException，不在其中）
            logger.warning(f"子任务异常（agent_id={context.agent_id}）: {exc}")
            prior = context.resume_state if isinstance(context.resume_state, dict) else {}
            invocation = int(prior.get("invocation_count") or 0) + 1
            return {
                "index": context.parent_tool_index,
                "tool_call": tool_call,
                "tool_name": SUB_AGENT_TOOL_NAME,
                "tool_args": {"task": context.task, **({"agent_id": context.agent_id} if context.is_resume else {})},
                "result": f"子任务执行失败：{exc}" + sub_agent_result_footer(
                    context.agent_id, "error", 0, invocation),
                "error": exc,
                "_sub_agent": {"agent_id": context.agent_id, "status": "error", "invocation": invocation},
            }
        finally:
            if _active_sub_agents.get(key) is registered:
                _active_sub_agents.pop(key, None)

    results = await asyncio.gather(*[_run_one(ctx) for ctx in contexts])
    return list(results)
