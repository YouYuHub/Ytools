"""会话历史与单轮工具轨迹的上下文压缩。

压缩模型被要求输出普通文本，不依赖 JSON mode 或结构化输出能力。原始工具结果仍会
完整推送给前端并写入 JSONL；仅下一次发送给模型的工作上下文会被替换为摘要。
"""
# from __future__ import annotations
# 标准库
from chat.protocols import supports_model, normalize_api_type
import asyncio
import inspect
import json
from dataclasses import dataclass
from functools import partial
from typing import Any
# 自定义模块
from chat.chat_llm import ChatLLM
from config import (
    ChatLLMRequest,
    DEFAULT_COMPACTION_RETRY_MAX_ATTEMPTS,
    DEFAULT_HISTORY_COMPACT_TARGET_TOKENS,
    DEFAULT_HISTORY_TRIGGER_RATIO,
    DEFAULT_SUMMARY_BUDGET_RATIO,
    DEFAULT_OVERSIZED_REJECT_FACTOR,
    DEFAULT_MAX_OVERSIZED_REJECTIONS,
    DEFAULT_TOOL_RESULT_RETURN_MAX_LENGTH,
)
from env_manager import (
    ChatModelConfigurationError,
    get_model_config,
    get_role_headers,
    get_role_parameter,
    get_role_selection,
    inject_custom_headers_into_config,
    load_var,
    require_default_chat_config,
)
from memory.chat_history_format import (
    SUMMARY_SECTION_FIELDS,
    format_tool_call_history_line,
    normalize_context_summary,
    parse_summary_sections,
    render_context_summary,
    round_entry_to_compaction_text,
    round_entry_to_context_messages,
    split_context_window,
)
from memory.chat_round_store import merge_usage_dict as _merge_usage_dict
from memory.file_memory import content_part_to_text
from .todo_runtime import latest_todo_exchanges
# 相对导入
from .chat_runtime import (
    estimate_messages_tokens,
    estimate_request_context_tokens,
    estimate_send_context_tokens,
    estimate_text_tokens,
    parse_return_length,
    resolve_config_max_input_tokens,
    resolve_model_max_input_tokens,
)

from util.logger import get_logger

logger = get_logger("factory.agent_runtime.context_compaction")



# 上下文压缩阈值 = min(聊天窗口, 压缩窗口) × trigger_ratio
# 单段摘要输出上限 = min(模型 maxOutputTokens, 单段上限, 摘要预算)
# 单段上限由 8k 提到 32k：批源预算放开后单批可喂满压缩模型输入窗口，
# 若输出仍封顶 8k，单批压缩比会到 50:1 量级，路径/数值/报错原文等
# 可核验细节会在摘要里被抹平（保真优先，见 _COMPACTION_MAX_SOURCE_OUTPUT_RATIO）。
_SUMMARY_SEGMENT_MAX_TOKENS = 32768
# 单批"源 : 摘要输出"的最大压缩比：每批摘要输出预算 = 本批源规模 ÷ 该比例，
# 使压缩比恒定（不会因某批源特别大就把细节压没），小批也不虚占输出预算。
_COMPACTION_MAX_SOURCE_OUTPUT_RATIO = 12
# 单批源预算占压缩模型窗口的比例上限；真实调用还会减去提示词/输出预留
# （见 summarize_context_text），0.75 会让每批白少喂约 1/6 窗口。
_COMPACTION_SOURCE_WINDOW_RATIO = 0.9
# 历史压缩目标的上下限（基数 = min(聊天窗口, 压缩窗口)）：
#   下限：窗口 < 500k → 窗口 × 8%；窗口 ≥ 500k → 固定 40k
#   上限：窗口 × 40%
# 用户设置小于下限时按下限计算（否则压不到位），大于上限时按上限计算。
_TARGET_LOWER_SMALL_WINDOW = 500_000
_TARGET_LOWER_SMALL_RATIO = 0.08
_TARGET_LOWER_LARGE_WINDOW_TOKENS = 40_000
_TARGET_UPPER_WINDOW_RATIO = 0.4
# 设了历史压缩目标时，摘要可占目标的比例（其余留给最近若干轮的原始对话）。
# 目标 80k → 摘要最多 ~48k，保留 ~32k 原始轮次可读。
_TARGET_SUMMARY_SHARE = 0.6
_OVERSIZED_PREVIEW_TOKEN_BUDGET = 2048
_OVERSIZED_FEEDBACK_EXCERPT_TOKEN_BUDGET = 600
_COMPACTION_EVENT_EXCERPT_TOKEN_BUDGET = 800
# 压缩调用链路重试固定间隔（秒）：不做成配置，避免配置项膨胀
_COMPACTION_RETRY_INTERVAL_SECONDS = 1.0
_ROUND_SUMMARY_MARKER = "_context_compaction_scope"
_ROUND_SUMMARY_INDEX_MARKER = "_context_compaction_index"
_ROUND_SUMMARY_SCOPE = "active_round"


def get_context_compaction_defaults() -> dict[str, int | float]:
    """返回前后端共用的历史压缩默认值，供配置接口和恢复默认功能使用。"""
    return {
        "trigger_ratio": DEFAULT_HISTORY_TRIGGER_RATIO,
        "summary_budget_ratio": DEFAULT_SUMMARY_BUDGET_RATIO,
        "target_tokens": DEFAULT_HISTORY_COMPACT_TARGET_TOKENS,
        "oversized_reject_factor": DEFAULT_OVERSIZED_REJECT_FACTOR,
        "max_oversized_rejections": DEFAULT_MAX_OVERSIZED_REJECTIONS,
    }


def resolve_compaction_retry_max_attempts() -> int:
    """压缩调用链路重试次数（聊天设置可配，持久化在 .env）。

    一次"尝试"=一条完整降级链（压缩模型 -> 失败时聊天模型重试）。
    返回值语义：正数 N = 完整降级链最多执行 N 次，耗尽后抛 ContextCompactionError
    终止任务；0 或负数 = 不限制（一直重试直到手动停止）。默认值与既有行为一致
    （此前跨轮压缩的外层 attempt (1, 2) 即 2 次尝试）。
    """
    try:
        return int(load_var(
            "COMPACTION_RETRY_MAX_ATTEMPTS", DEFAULT_COMPACTION_RETRY_MAX_ATTEMPTS
        ))
    except (TypeError, ValueError):
        return DEFAULT_COMPACTION_RETRY_MAX_ATTEMPTS


class ContextCompactionError(RuntimeError):
    """压缩彻底失败：压缩模型与聊天模型均不可用——调用方应终止当前任务。

    与 ChatModelConfigurationError（配置问题）不同，此异常表示实际调用链路
    已按"压缩模型 -> 聊天模型重试"降级过仍失败，不再做节选降级。
    """


@dataclass(frozen=True)
class ContextCompactionSettings:
    """从环境配置加载的上下文压缩策略。

    压缩模型选择不在此处读取：统一由 models.json 顶层 `model_selection.compaction_model`
    管理（见 resolve_context_compaction_model_config），未配置时跟随当前聊天模型。

    历史轮次窗口（原 keep_rounds）已废弃：历史不再按"保留最近 N 轮"限制，
    只按压缩阈值与目标预算控制规模。
    """
    trigger_ratio: float
    # 累计摘要总预算占聊天与压缩模型较小窗口的比例
    summary_budget_ratio: float
    oversized_reject_factor: float
    max_oversized_rejections: int
    # 压缩目标（tokens）：独立历史压缩时约束历史部分；任务内压缩时约束完整请求窗口，
    # 两种场景均与触发阈值解耦；0 表示不设目标（仅按阈值/可用空间压缩）。
    target_tokens: int = 0
    # 独立子模型的输入窗口；未指定时沿用主聊天模型。只用于运行时预算计算。
    input_window_override: int | None = None


@dataclass(frozen=True)
class SummaryBuildResult:
    text: str
    source_was_truncated: bool
    used_fallback: bool
    usage: dict[str, Any] | None = None
    # 本次实际生效的单段输出上限（tokens）：供 done 事件展示"这批摘要被允许写多长"，
    # 便于核对压缩比是否符合保真预期；旧构造点不传时为 None（向后兼容）。
    output_token_limit: int | None = None
    # 超长来源完整分段送入摘要模型时的原文分段数；不是摘要合并层的调用数。
    source_chunk_count: int = 1
    source_was_chunked: bool = False


@dataclass(frozen=True)
class RoundContextCompactionResult:
    messages: list[dict[str, Any]]
    triggered: bool
    before_tokens: int
    after_tokens: int
    used_fallback: bool = False
    summary_text: str | None = None
    summary_blocks: list[dict[str, Any]] | None = None
    compress_index: int = 0
    usage: dict[str, Any] | None = None


def _compaction_model_from_selection() -> tuple[str | None, str | None, str | None]:
    """从 models.json 顶层 model_selection.compaction_model 读取压缩模型选择（含 api_type）。"""
    selection = get_role_selection("compaction_model")
    return (
        _normalize_optional_name(selection.get("ownership_name")),
        _normalize_optional_name(selection.get("model_name")),
        _normalize_optional_name(selection.get("api_type")),
    )


def _parse_positive_int(value: Any, default: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def _parse_trigger_ratio(value: Any, default: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if parsed <= 0:
        return default
    # 保留系统提示词、当前输入和工具定义的余量，避免压缩触发得太晚。
    return min(parsed, 0.95)


def _parse_summary_budget_ratio(value: Any, default: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if parsed <= 0:
        return default
    # 摘要预算不应超过单轮阈值的一半，防止摘要本身挤占工具轨迹空间。
    return min(parsed, 0.5)


def _parse_oversized_reject_factor(value: Any, default: float) -> float:
    """超大结果拒绝系数；<=0 表示关闭该功能，上限 10 防止误配置。"""
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if parsed <= 0:
        return 0.0
    return min(parsed, 10.0)


def _parse_target_tokens(value: Any, default: int) -> int:
    """历史压缩目标（tokens）：0/负数/非法 = 不设目标（0）；上限 100 万防误配置。

    与其它比例型配置不同，这里 0 是合法值（关闭目标），不能回落为默认值。
    """
    try:
        parsed = int(float(value))
    except (TypeError, ValueError):
        return default
    if parsed <= 0:
        return 0
    return min(parsed, 1_000_000)


def _normalize_optional_name(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip()
    return normalized or None


def _to_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(value).strip()


def _truncate_text_to_token_budget(text: str, token_budget: int) -> str:
    """保留文本头尾，按轻量估算裁剪到指定 token 预算内。"""
    normalized = _to_text(text)
    if not normalized or token_budget <= 0:
        return ""
    total_tokens = estimate_text_tokens(normalized)
    if total_tokens <= token_budget:
        return normalized

    marker = "\n…【中间内容因上下文预算已省略】…\n"
    marker_tokens = estimate_text_tokens(marker)
    if token_budget <= marker_tokens + 8:
        # 预算极小时宁可保留开头的关键标识，也不制造超过预算的大摘要。
        char_count = max(1, int(len(normalized) * token_budget / max(total_tokens, 1)))
        return normalized[:char_count]

    available_budget = max(1, token_budget - marker_tokens)
    # 估算公式只是字符密度的粗估（ASCII÷4 + 非ASCII），对密集 ASCII / 代码 / JSON
    # 场景可能低估真实 token；若按 100% 预算裁剪，估算偏差会直接传导到上游模型输入，
    # 存在撑爆窗口的风险（且迭代收紧只按自身估算测量，无法修正系统性低估）。
    # 因此头尾合计只使用预算的 80%（头部 45% + 尾部 35%），预留约 20% 余量
    # 吸收估算误差；尾部占比相对提高（35/80=43.75%），
    # 因为工具输出/日志的结论与错误通常出现在末尾。
    retained_fraction = 0.45 + 0.35
    estimated_chars = max(
        2,
        int(len(normalized) * available_budget * retained_fraction / max(total_tokens, 1)),
    )
    head_chars = max(1, int(estimated_chars * (0.45 / retained_fraction)))
    tail_chars = max(1, estimated_chars - head_chars)
    candidate = normalized[:head_chars] + marker + normalized[-tail_chars:]

    # 估算公式会受中英文比例变化影响，少量迭代收紧以防超出模型输入预算。
    for _ in range(4):
        candidate_tokens = estimate_text_tokens(candidate)
        if candidate_tokens <= token_budget:
            return candidate
        scale = max(0.1, token_budget / max(candidate_tokens, 1))
        head_chars = max(1, int(head_chars * scale))
        tail_chars = max(1, int(tail_chars * scale))
        candidate = normalized[:head_chars] + marker + normalized[-tail_chars:]
    return candidate


def _split_text_to_token_chunks(text: str, token_budget: int) -> list[str]:
    """按段落/行边界切分长文本，必要时硬切；拼接所有片段可还原全部输入。"""
    normalized = _to_text(text)
    if not normalized:
        return []
    budget = max(1, int(token_budget))
    if estimate_text_tokens(normalized) <= budget:
        return [normalized]

    chunks: list[str] = []
    start = 0
    while start < len(normalized):
        remaining = normalized[start:]
        if estimate_text_tokens(remaining) <= budget:
            chunks.append(remaining)
            break

        # 二分求不超预算的最大字符前缀，再优先回退到消息/行边界。
        low, high = 1, len(remaining)
        while low < high:
            middle = (low + high + 1) // 2
            if estimate_text_tokens(remaining[:middle]) <= budget:
                low = middle
            else:
                high = middle - 1
        cut = max(1, low)
        preferred_start = max(1, int(cut * 0.65))
        boundary = -1
        for separator in ("\n\n", "\n", " "):
            candidate = remaining.rfind(separator, preferred_start, cut)
            if candidate >= preferred_start:
                boundary = candidate + len(separator)
                break
        if boundary > 0:
            cut = boundary
        chunks.append(remaining[:cut])
        start += cut
    return chunks


def _summary_output_token_limit(
    tool_request: ChatLLMRequest,
    model_config: dict[str, Any],
    *,
    output_token_budget: int | None = None,
    segment_output_limit: int | None = None,
) -> int:
    """单段摘要输出上限 = min(模型 maxOutputTokens, 单段上限, 摘要预算)。

    `output_token_budget` 为调用方传入的摘要预算（如单轮摘要总预算的剩余份额）；
    未传时只受模型输出能力与单段上限约束（跨轮 chunk 摘要场景）。
    `segment_output_limit` 进一步收窄单段上限（跨轮按批源规模推导保真输出预算，
    见 _batch_summary_output_budget）；两者取更小值。
    """
    model_limit = _parse_positive_int(model_config.get("maxOutputTokens"), _SUMMARY_SEGMENT_MAX_TOKENS)
    limit = min(_SUMMARY_SEGMENT_MAX_TOKENS, model_limit)
    if segment_output_limit is not None and segment_output_limit > 0:
        limit = min(limit, segment_output_limit)
    if output_token_budget is not None and output_token_budget > 0:
        limit = min(limit, output_token_budget)
    return max(64, limit)


def _batch_summary_output_budget(
    chunk_source_tokens: int,
    summary_total_budget: int,
) -> int:
    """按批源规模推导该批的摘要输出预算（保真压缩比约束）。

    保真优先：压缩比恒定在 _COMPACTION_MAX_SOURCE_OUTPUT_RATIO 附近，而不是让
    每批都去撞单段上限——批量放开后若输出仍封顶，压缩比会随批源线性升高，
    细节被抹平。上限仍受累计摘要总预算（summary_total_budget）约束，防止单批
    摘要一次吃掉整个累计摘要预算。
    """
    if chunk_source_tokens <= 0:
        return max(64, summary_total_budget)
    scaled = int(chunk_source_tokens / _COMPACTION_MAX_SOURCE_OUTPUT_RATIO)
    return max(1024, min(summary_total_budget, scaled))


def _clean_summary_text(value: Any) -> str:
    text = _to_text(value)
    if text.startswith("```"):
        lines = text.splitlines()
        if lines:
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    return text



def load_context_compaction_settings() -> ContextCompactionSettings:
    """读取环境变量并做运行时安全规整。"""
    return ContextCompactionSettings(
        trigger_ratio=_parse_trigger_ratio(
            load_var("HISTORY_COMPACT_TRIGGER_RATIO", DEFAULT_HISTORY_TRIGGER_RATIO),
            DEFAULT_HISTORY_TRIGGER_RATIO,
        ),
        summary_budget_ratio=_parse_summary_budget_ratio(
            load_var("HISTORY_COMPACT_SUMMARY_BUDGET_RATIO", DEFAULT_SUMMARY_BUDGET_RATIO),
            DEFAULT_SUMMARY_BUDGET_RATIO,
        ),
        oversized_reject_factor=_parse_oversized_reject_factor(
            load_var("HISTORY_COMPACT_REJECT_OVERSIZED_FACTOR", DEFAULT_OVERSIZED_REJECT_FACTOR),
            DEFAULT_OVERSIZED_REJECT_FACTOR,
        ),
        max_oversized_rejections=_parse_positive_int(
            load_var("HISTORY_COMPACT_MAX_OVERSIZED_REJECTIONS", DEFAULT_MAX_OVERSIZED_REJECTIONS),
            DEFAULT_MAX_OVERSIZED_REJECTIONS,
        ),
        target_tokens=_parse_target_tokens(
            load_var("HISTORY_COMPACT_TARGET_TOKENS", DEFAULT_HISTORY_COMPACT_TARGET_TOKENS),
            DEFAULT_HISTORY_COMPACT_TARGET_TOKENS,
        ),
    )


def resolve_context_compaction_model_config(
    settings: ContextCompactionSettings | None = None,
) -> dict[str, Any]:
    """解析压缩模型配置；未配置或配置不可用时使用当前聊天模型。

    压缩模型统一由 models.json 顶层 `model_selection.compaction_model` 管理，
    不再从 .env 读取或写入（HISTORY_COMPACT_MODEL_PROVIDER/NAME 已弃用）。
    配置的压缩模型在 models.json 中不存在、或协议不支持时，
    回退为当前聊天模型（运行时支持 Chat Completions / Messages）。
    """
    provider, model, _ = _compaction_model_from_selection()
    config = None
    if provider:
        candidate = get_model_config(provider, model)
        if candidate is not None and supports_model(candidate):
            # 压缩角色的自定义请求头随配置注入（ChatLLM 构造 HTTP 时读取 _custom_headers）
            config = inject_custom_headers_into_config(candidate, get_role_headers("compaction_model"))
        else:
            logger.warning(f"压缩模型不可用（{provider} / {model}），回退为当前聊天模型执行压缩")
    if config is None:
        # 回退聊天模型：require_default_chat_config 已注入聊天角色头
        config = require_default_chat_config()
    return config


def get_context_compaction_model_status(
    settings: ContextCompactionSettings | None = None,
) -> dict[str, Any]:
    """返回压缩模型选择及其有效解析状态，供配置接口展示。"""
    provider, model, api_type = _compaction_model_from_selection()
    configured = None
    if provider or model:
        configured = {
            "provider": provider,
            "model": model,
            "api_type": api_type,
            "parameter": get_role_selection("compaction_model").get("parameter") or {},
        }
    status: dict[str, Any] = {
        "configured": configured,
        "uses_active_chat_model": configured is None,
        "effective": None,
        "valid": False,
        "error": None,
    }
    try:
        config = resolve_context_compaction_model_config(settings)
    except ChatModelConfigurationError as exc:
        status["error"] = str(exc)
        return status

    status["valid"] = True
    status["effective"] = {
        "provider": config.get("selected_provider_name"),
        "model": config.get("selected_model_name"),
        "model_id": config.get("selected_model_id"),
        "api_type": config.get("apiType") or "chat-completions",
        "max_input_tokens": resolve_config_max_input_tokens(config),
    }
    return status


def resolve_effective_window(
    settings: ContextCompactionSettings | None = None,
) -> int:
    """有效窗口 = min(聊天模型窗口, 压缩模型窗口)。

    压缩阈值、压缩目标上下限、超大结果拒绝阈值都以它为基数：取两者较小者，
    保证压缩产物（摘要）能同时放进聊天与压缩模型的上下文。
    解析压缩模型失败时退化为聊天窗口。
    """
    settings = settings or load_context_compaction_settings()
    chat_window = settings.input_window_override or resolve_model_max_input_tokens(default=8192)
    try:
        compaction_window = resolve_config_max_input_tokens(
            resolve_context_compaction_model_config(settings),
            default=8192,
        )
    except ChatModelConfigurationError:
        compaction_window = chat_window
    return max(1024, min(chat_window, compaction_window))


def resolve_context_compaction_threshold(
    settings: ContextCompactionSettings | None = None,
) -> int:
    """上下文压缩触发阈值（跨轮历史与单轮工具轨迹共用）。

    阈值 = min(聊天模型窗口, 压缩模型窗口) × trigger_ratio；
    以两者较小窗口为基数，保证压缩产物能同时放进聊天与压缩模型的上下文。
    返回 0 表示功能关闭（trigger_ratio <= 0，正常配置解析不会出现）。
    """
    settings = settings or load_context_compaction_settings()
    if settings.trigger_ratio <= 0:
        return 0
    window = resolve_effective_window(settings)
    return max(1024, int(window * settings.trigger_ratio))


def resolve_oversized_result_token_threshold(
    settings: ContextCompactionSettings | None = None,
) -> int:
    """超大工具结果的拒绝阈值。

    阈值 = min(聊天模型窗口, 压缩模型窗口) × oversized_reject_factor；
    返回 0 表示功能关闭。该阈值保证"先于压缩"拦截：超过它的大结果即使走
    head/tail 截断压缩，中段信息丢失也已不可接受。
    """
    settings = settings or load_context_compaction_settings()
    if settings.oversized_reject_factor <= 0:
        return 0
    window = resolve_effective_window(settings)
    return max(1024, int(window * settings.oversized_reject_factor))


def resolve_summary_total_budget(
    settings: ContextCompactionSettings | None = None,
) -> int:
    """摘要总预算 = min(聊天窗口, 压缩窗口) × summary_budget_ratio。

    与压缩触发阈值使用同一有效窗口，保证摘要能放进两种模型的上下文。
    """
    settings = settings or load_context_compaction_settings()
    window = resolve_effective_window(settings)
    return max(1024, int(window * settings.summary_budget_ratio))


def resolve_history_target_tokens(
    settings: ContextCompactionSettings | None = None,
) -> int:
    """压缩目标（tokens）：>0 时限制**历史部分**预算（不含固定开销）。

    与触发阈值解耦：阈值决定“何时压”，目标决定“压到多小”。语义是纯粹的
    “历史对话可保留上限”——不背系统提示词、工具定义、当前轮用户消息、
    摘要预留这些不可压缩的固定开销（旧实现把它们从目标里扣，小目标会被
    扣成负→兑底 2048，历史被压得几乎清零）。

    与动态可用空间的关系：任务内压缩取 min(历史目标, 动态可用空间)，所以
    设得比可用空间大不会超窗；设得小则压得更彻底。

    **用户值会被夹取到有效区间**（`_clamp_history_target_tokens`）：
    - 下限：窗口 < 500k 时取 窗口 × 8%；窗口 ≥ 500k 时取 40k。
      低于下限时摘要压不到位、压缩收益被保留轮次吃掉（用户设置更小也按下限算）。
    - 上限：窗口 × 40%。超过上限会与触发阈值/窗口余量冲突（压无可压）。

    0 表示不设固定目标，完全由动态可用空间决定。
    """
    settings = settings or load_context_compaction_settings()
    raw = max(0, int(getattr(settings, "target_tokens", 0) or 0))
    if raw <= 0:
        return 0
    return _clamp_history_target_tokens(raw, settings)


def _clamp_history_target_tokens(
    value: int,
    settings: ContextCompactionSettings | None = None,
) -> int:
    """把历史压缩目标夹取到 [下限, 上限]（均为窗口派生值）。

    下限：窗口 < `_TARGET_LOWER_SMALL_WINDOW`（500k）→ 窗口 × 8%；
          窗口 ≥ 500k → 固定 `_TARGET_LOWER_LARGE_WINDOW_TOKENS`（40k）。
    上限：窗口 × 40%。
    下限高于上限时（极小窗口的边界情形）取上限，保证区间有效。
    """
    settings = settings or load_context_compaction_settings()
    window = resolve_effective_window(settings)
    if window < _TARGET_LOWER_SMALL_WINDOW:
        lower = int(window * _TARGET_LOWER_SMALL_RATIO)
    else:
        lower = _TARGET_LOWER_LARGE_WINDOW_TOKENS
    upper = int(window * _TARGET_UPPER_WINDOW_RATIO)
    lower = max(1024, lower)
    upper = max(lower, upper)
    return max(lower, min(int(value), upper))


def resolve_history_target_limits(
    settings: ContextCompactionSettings | None = None,
) -> tuple[int, int]:
    """返回历史压缩目标的 (下限, 上限)，供前端提示"可设区间"。"""
    settings = settings or load_context_compaction_settings()
    window = resolve_effective_window(settings)
    if window < _TARGET_LOWER_SMALL_WINDOW:
        lower = max(1024, int(window * _TARGET_LOWER_SMALL_RATIO))
    else:
        lower = _TARGET_LOWER_LARGE_WINDOW_TOKENS
    upper = max(lower, int(window * _TARGET_UPPER_WINDOW_RATIO))
    return lower, upper


def resolve_effective_summary_budget(
    settings: ContextCompactionSettings | None = None,
    target_tokens: int | None = None,
) -> int:
    """目标模式下收紧后的摘要预算：给"保留的原始轮次"留出空间。

    设了历史目标时，若摘要本身就能吃掉整个目标（如目标 80k、摘要预算 79.2k），
    压缩后历史仍接近目标上限、且几乎没有原始轮次可读。这里按目标的固定比例
    （_TARGET_SUMMARY_SHARE）封顶，其余额度留给最近若干轮的原始对话。
    """
    settings = settings or load_context_compaction_settings()
    base = resolve_summary_total_budget(settings)
    target = resolve_history_target_tokens(settings) if target_tokens is None else int(target_tokens)
    if target <= 0:
        return base
    return max(1024, min(base, int(target * _TARGET_SUMMARY_SHARE)))


def make_oversized_result_preview(
    result_text: str,
    token_budget: int = _OVERSIZED_PREVIEW_TOKEN_BUDGET,
) -> str:
    """把被拒绝的超大工具结果裁剪成头尾节选，仅用于 JSONL 记录，不进入模型上下文。"""
    return _truncate_text_to_token_budget(result_text, token_budget)


def build_oversized_tool_feedback(
    tool_name: str,
    estimated_tokens: int,
    threshold: int,
    result_text: str | None = None,
    excerpt_token_budget: int = _OVERSIZED_FEEDBACK_EXCERPT_TOKEN_BUDGET,
) -> str:
    """构造给模型的超长反馈文案：告知结果过大并引导重新考虑工具使用。

    `result_text` 非空时，文案附带该结果的头尾节选（复用 head 45% + tail 35%
    截断比例与省略标记），给模型提供缩小查询范围的具体线索；不传则保持纯提示。
    """
    estimate_k = round(estimated_tokens / 1000, 1)
    threshold_k = round(threshold / 1000, 1)
    feedback = (
        f"工具 {tool_name} 的返回结果过大：估算约 {estimate_k}k token，"
        f"超过 {threshold_k}k 的上下文预算，结果无法纳入模型上下文。"
        "请重新考虑工具使用方式：例如缩小查询范围、添加过滤/限制参数、分批获取，"
        "或改用能返回精炼结果的工具。请不要原样重试同样的调用。"
    )
    if result_text:
        excerpt = _truncate_text_to_token_budget(result_text, excerpt_token_budget)
        if excerpt:
            feedback += (
                "\n\n为帮助你重新规划，以下是该结果的头尾节选（中间部分已省略）：\n"
                f"{excerpt}"
            )
    return feedback


def _sse_frame_payload(chunk: Any) -> dict[str, Any] | None:
    """解析 ChatLLM 流式输出的单条 SSE 文本帧为 JSON dict。

    与 chat_factory._parse_sse_event 同规则（此处独立实现以避免反向依赖）：
    - 非 data: 行 / 空行 / 无法解析 -> None
    - "data: [DONE]" -> {"done": True}
    """
    if not isinstance(chunk, str):
        return None
    line = chunk.strip()
    if not line.startswith("data:"):
        return None
    payload_text = line[len("data:"):].strip()
    if payload_text == "[DONE]":
        return {"done": True}
    if not payload_text:
        return None
    try:
        parsed = json.loads(payload_text)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _summary_prompt_text(*, scope, output_tokens, source_tokens_hint, concise,
                         _source_part=None, _summarize_segments=False):
    """压缩 prompt 组装（独立函数以便单测断言保真指令；语义与内联版一致）。"""
    prompt = (
        f"你是{scope}压缩器。请把用户任务、已确认事实、关键数值、路径、错误信息、"
        "工具执行结论以及仍需继续的事项压缩为后续模型可直接使用的中文备忘。\n"
        "输出时尽量按以下标题分段组织，没有对应内容的段落整体省略，标题必须原样使用：\n"
        "【任务目标】- 当前正在完成的任务目标\n"
        "【已完成工作】- 已完成的关键步骤与结果\n"
        "【关键设计决定】- 关键决策及选择原因（例如选定某方案/路径/工具的原因）\n"
        "【未解决问题】- 仍需继续、受阻或下一步要做的事项\n"
        "【重要文件】- 涉及的关键文件/路径及其作用\n"
        "段落内使用短项目符号。只输出普通文本，不要输出 JSON、XML、代码围栏或任何固定数据结构。\n"
        "工具原始输出很长时，只保留会影响后续决策的结果、证据、错误和下一步。\n"
        "如果来源中包含形如 `[sub_agent_id=agent_xxx | ...]` 的子智能体标识行，必须逐条原样保留在摘要中"
        "（这是后续用 sub_agent(agent_id=...) 接续子任务的唯一凭证，改写或省略会导致无法接续；不要合并改写 ID 本身）。\n"
        f"输出规模：本次输入约 {source_tokens_hint} tokens，你最多可写 {output_tokens} tokens 的摘要。"
    )
    if concise:
        prompt += (
            "**只保留核心内容，尽量精简**：任务目标、关键结论与决定、"
            "必要的文件路径/命令/参数、未完成事项；省略过程性叙述、重复内容、"
            "可推导的中间细节与失败尝试的完整报错，条目尽量短。"
            "目标是让后续模型知道「在做什么、做到哪、下一步做什么」即可。"
            "例外：子智能体标识行（`[sub_agent_id=...]`）不属于可省略的过程叙述，必须原样保留。"
        )
    else:
        prompt += (
            "在预算内尽量保留可核验细节（精确路径、文件名、行号、命令、参数、数值、"
            "报错原文、函数/变量名、接口与字段名、已完成与未完成的明确边界），"
            "宁可多写也不要为了简短而抹掉这些细节；确实没有信息量的寒暄、重复过程可省略。"
        )
    if scope == "累计历史摘要" and _source_part is None:
        prompt += (
            "这是已有累计摘要与新增历史的合并任务：必须继承已有摘要中仍有效的事实、"
            "设计决定、文件路径、子智能体标识行和未解决事项，同时吸收新增内容；不要只输出新增部分。"
        )
    if _source_part is not None:
        part_index, part_count = _source_part
        prompt += (
            f"当前是超长来源的第 {part_index}/{part_count} 段，不是完整会话。"
            "只记录本段有明确依据的信息，不要推断整个任务已完成，也不要补造其他段的内容。"
        )
    if _summarize_segments:
        prompt += (
            "输入由同一来源的连续分段摘要组成。合并时去除重复，保留每段独有的事实、"
            "数值、路径、决定、子智能体标识行和未完成事项；不能因后段内容覆盖前段而遗漏仍有效的信息。"
        )
    return prompt


async def summarize_context_text(
    source_text: str,
    tool_request: ChatLLMRequest,
    *,
    scope: str,
    settings: ContextCompactionSettings | None = None,
    output_token_budget: int | None = None,
    segment_output_limit: int | None = None,
    delta_emitter: Any | None = None,
    concise: bool | None = None,
    _source_part: tuple[int, int] | None = None,
    _summarize_segments: bool = False,
    _preserve_source_whitespace: bool = False,
) -> SummaryBuildResult:
    """用配置的压缩模型将内容变成普通文本摘要。

    重试策略（聊天设置可配 COMPACTION_RETRY_MAX_ATTEMPTS，固定间隔 1 秒）：
    每次"尝试"=一条完整降级链——压缩模型 ->（失败或返回空时）当前聊天模型重试一次。
    与压缩模型配置不同源时的整条降级链按配置次数重复；重试耗尽（或同源链路失败）
    抛 ContextCompactionError 终止任务，不再做节选降级。0 或负数=不限制（一直重试）。
    `output_token_budget` 用于把单段摘要约束在摘要预算之内（单轮场景）；
    `segment_output_limit` 为跨轮按批源规模推导的保真输出预算（见
    _batch_summary_output_budget），进一步收窄单段上限。

    `delta_emitter` 为可选异步回调：提供时压缩请求走**流式接口**，模型每产生
    一段思考/正文增量即回调一次 `{"reasoning_content"?: chunk, "content"?: chunk}`
    （与聊天 SSE 字段同名），供调用方实时转发给前端渲染；未提供时保持原有
    非流式调用。两种模式的最终摘要文本、usage 口径完全一致。
    """
    settings = settings or load_context_compaction_settings()
    try:
        model_config = resolve_context_compaction_model_config(settings)
    except ChatModelConfigurationError as exc:
        raise ContextCompactionError(f"压缩模型与聊天模型配置均无效：{exc}") from exc

    output_tokens = _summary_output_token_limit(
        tool_request, model_config,
        output_token_budget=output_token_budget,
        segment_output_limit=segment_output_limit,
    )
    # 源规模提示（保真/精简指导用）：按裁剪前的原始源文本估算，让压缩模型知道
    # "这批有多少料、允许写多长"。
    source_tokens_hint = estimate_text_tokens(source_text)
    # 精简模式：设了历史压缩目标（或调用方显式要求）时，只保留核心内容——
    # 目标是压低后续单次输入成本，细节让位于"够用即可"。
    concise = resolve_history_target_tokens(settings) > 0 if concise is None else bool(concise)
    prompt = _summary_prompt_text(
        scope=scope, output_tokens=output_tokens, source_tokens_hint=source_tokens_hint,
        concise=concise, _source_part=_source_part, _summarize_segments=_summarize_segments)
    max_input_tokens = resolve_config_max_input_tokens(model_config)
    source_budget = max(
        256,
        max_input_tokens - estimate_text_tokens(prompt) - output_tokens - 256,
    )
    normalized_source = (
        source_text
        if _preserve_source_whitespace and isinstance(source_text, str)
        else _to_text(source_text)
    )
    source_tokens = estimate_text_tokens(normalized_source)

    # 超过单次输入窗口时，不再头尾裁剪并静默丢掉中段。按消息/段落/行边界
    # 切成完整覆盖的片段，各自摘要后再递归汇总；fallback 聊天模型窗口更小时，
    # 也提前按较小窗口切片，避免降级调用再次裁掉片段中段。
    if source_tokens > source_budget:
        safe_source_budget = source_budget
        try:
            fallback_config = require_default_chat_config()
        except Exception:
            fallback_config = None
        if isinstance(fallback_config, dict):
            same_model = (
                str(fallback_config.get("selected_provider_name") or "")
                == str(model_config.get("selected_provider_name") or "")
                and str(fallback_config.get("selected_model_id") or "")
                == str(model_config.get("selected_model_id") or "")
            )
            if not same_model:
                fallback_output_tokens = _summary_output_token_limit(
                    tool_request,
                    fallback_config,
                    output_token_budget=output_token_budget,
                    segment_output_limit=segment_output_limit,
                )
                fallback_source_budget = max(
                    256,
                    resolve_config_max_input_tokens(fallback_config)
                    - estimate_text_tokens(prompt)
                    - fallback_output_tokens
                    - 256,
                )
                safe_source_budget = min(safe_source_budget, fallback_source_budget)

        # 留 20% 余量吸收 token 估算误差；切分器仍会逐段核对估算预算。
        chunk_budget = max(128, int(safe_source_budget * 0.8))
        source_chunks = _split_text_to_token_chunks(normalized_source, chunk_budget)
        if len(source_chunks) > 1:
            logger.info(f"压缩源 {source_tokens} tokens 超过单次输入预算 "
                f"{safe_source_budget}，完整切分为 {len(source_chunks)} 段后分级汇总")
            partial_results: list[SummaryBuildResult] = []
            for index, source_chunk in enumerate(source_chunks, start=1):
                chunk_tokens = estimate_text_tokens(source_chunk)
                chunk_output_budget = max(
                    64,
                    min(
                        output_tokens,
                        max(1024, int(chunk_tokens / _COMPACTION_MAX_SOURCE_OUTPUT_RATIO)),
                    ),
                )
                partial_results.append(await summarize_context_text(
                    source_chunk,
                    tool_request,
                    scope=scope,
                    settings=settings,
                    output_token_budget=chunk_output_budget,
                    delta_emitter=delta_emitter,
                    concise=concise,
                    _source_part=(index, len(source_chunks)),
                    _summarize_segments=_summarize_segments,
                    _preserve_source_whitespace=True,
                ))

            partial_source = "\n\n".join(
                f"【来源分段摘要 {index}/{len(partial_results)}】\n{result.text}"
                for index, result in enumerate(partial_results, start=1)
            )
            merged_result = await summarize_context_text(
                partial_source,
                tool_request,
                scope=scope,
                settings=settings,
                output_token_budget=output_tokens,
                delta_emitter=delta_emitter,
                concise=concise,
                _summarize_segments=True,
                _preserve_source_whitespace=True,
            )
            merged_usage: dict[str, Any] = {}
            for result in partial_results:
                if isinstance(result.usage, dict):
                    _merge_usage_dict(merged_usage, result.usage)
            if isinstance(merged_result.usage, dict):
                _merge_usage_dict(merged_usage, merged_result.usage)
            return SummaryBuildResult(
                text=merged_result.text,
                source_was_truncated=(
                    merged_result.source_was_truncated
                    or any(result.source_was_truncated for result in partial_results)
                ),
                used_fallback=(
                    merged_result.used_fallback
                    or any(result.used_fallback for result in partial_results)
                ),
                usage=merged_usage or None,
                output_token_limit=output_tokens,
                source_chunk_count=len(source_chunks),
                source_was_chunked=True,
            )

    bounded_source = (
        normalized_source
        if source_tokens <= source_budget
        else _truncate_text_to_token_budget(normalized_source, source_budget)
    )
    source_was_truncated = bounded_source != normalized_source
    summary_request = _build_summary_request(prompt, bounded_source, output_tokens, tool_request.session_id)

    async def _invoke_non_stream(request: ChatLLMRequest, config: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
        result = await asyncio.to_thread(
            partial(
                ChatLLM.chat_completions,
                request=request,
                stream=False,
                model_config=config,
            )
        )
        if inspect.isawaitable(result):
            result = await result
        text = ""
        if isinstance(result, dict):
            if result.get("refusal") or result.get("context_window_exceeded"):
                raise RuntimeError("Messages 压缩响应拒绝请求或上下文窗口已用尽")
            text = _clean_summary_text(result.get("content") or result.get("reasoning_content"))
        if not text:
            raise RuntimeError("压缩模型返回了空内容")
        # 防止少数服务端忽略 max_tokens，反过来放大下一轮的上下文。
        text = _truncate_text_to_token_budget(text, max(128, output_tokens * 2))
        usage = result.get("usage") if isinstance(result, dict) and isinstance(result.get("usage"), dict) else None
        return text, usage

    async def _invoke_stream(request: ChatLLMRequest, config: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
        """流式压缩：逐帧解析 SSE，把思考/正文增量实时回调给 delta_emitter。

        - reasoning_content / content 增量分别累积，最终摘要只取正文；
        - 带 retry 标记的错误帧是客户端内部重连提示，忽略；
        - 其余错误帧记录 last_error，若整条流没有产出正文则作为失败原因抛出，
          交给上层走"压缩模型 -> 聊天模型重试"降级链。
        """
        generator = ChatLLM.chat_completions(
            request=request,
            stream=True,
            model_config=config,
        )
        if inspect.isawaitable(generator):
            generator = await generator
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        usage: dict[str, Any] | None = None
        last_error = ""
        messages_mode = normalize_api_type(config.get("apiType")) in {"messages", "responses"}
        response_complete = False
        try:
            async for chunk in generator:
                frame = _sse_frame_payload(chunk)
                if frame is None:
                    continue
                if frame.get("done"):
                    break
                if messages_mode and frame.get("stream_truncated"):
                    raise RuntimeError("Messages 压缩流提前断开，未完成的摘要不能替换历史")
                if frame.get("response_complete"):
                    response_complete = True
                if messages_mode and (frame.get("refusal") or frame.get("context_window_exceeded")):
                    raise RuntimeError("Messages 压缩响应拒绝请求或上下文窗口已用尽")
                error_text = frame.get("error")
                if error_text:
                    if messages_mode and not frame.get("retrying"):
                        raise RuntimeError(str(error_text))
                    if not frame.get("retry"):
                        last_error = str(error_text)
                    continue
                reasoning_chunk = frame.get("reasoning_content")
                content_chunk = frame.get("content")
                has_reasoning = isinstance(reasoning_chunk, str) and bool(reasoning_chunk)
                has_content = isinstance(content_chunk, str) and bool(content_chunk)
                if has_reasoning:
                    reasoning_parts.append(reasoning_chunk)
                if has_content:
                    content_parts.append(content_chunk)
                if (has_reasoning or has_content) and delta_emitter is not None:
                    delta_payload: dict[str, Any] = {}
                    if has_reasoning:
                        delta_payload["reasoning_content"] = reasoning_chunk
                    if has_content:
                        delta_payload["content"] = content_chunk
                    try:
                        await delta_emitter(delta_payload)
                    except Exception as exc:
                        logger.warning(f"压缩增量事件推送失败：{exc}")
                if isinstance(frame.get("usage"), dict):
                    usage = frame["usage"]
        finally:
            closer = getattr(generator, "aclose", None)
            if closer is not None:
                await closer()
        text = "".join(content_parts).strip()
        if messages_mode and not response_complete:
            raise RuntimeError("Messages 压缩响应未完整结束，摘要未提交")
        if not text:
            hint = f"（服务端错误：{last_error}）" if last_error else ""
            raise RuntimeError(f"压缩模型返回了空内容{hint}")
        text = _clean_summary_text(text)
        # 防止少数服务端忽略 max_tokens，反过来放大下一轮的上下文。
        text = _truncate_text_to_token_budget(text, max(128, output_tokens * 2))
        return text, usage

    async def _invoke(request: ChatLLMRequest, config: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
        request = request.model_copy(deep=True)
        # A fallback may use a different protocol. Resolve parameters for the
        # actual model rather than leaking the compaction role's Chat defaults.
        messages_mode = normalize_api_type(config.get('apiType')) in {'messages', 'responses'}
        changed_protocol = normalize_api_type(config.get('apiType')) != normalize_api_type(model_config.get('apiType'))
        if messages_mode or changed_protocol:
            selected = get_role_selection("compaction_model")
            same_role = (selected.get("ownership_name") == config.get("selected_provider_name")
                         and selected.get("model_name") == config.get("selected_model_name"))
            params = get_role_parameter("compaction_model" if same_role else "chat_model")
            rebuilt = _build_summary_request(prompt, request.messages[-1].content,
                                             request.max_tokens, request.session_id, parameter=params)
            rebuilt.max_tokens = min(request.max_tokens, rebuilt.max_tokens)
            if messages_mode:
                for key in ('temperature', 'top_p', 'presence_penalty', 'reasoning_effort'):
                    if key not in params:
                        rebuilt.model_fields_set.discard(key)
            request = rebuilt
        if delta_emitter is None:
            return await _invoke_non_stream(request, config)
        return await _invoke_stream(request, config)

    retry_max_attempts = resolve_compaction_retry_max_attempts()
    # 展示/日志口径：0 或负数表示不限制
    retry_limit_label = str(retry_max_attempts) if retry_max_attempts > 0 else "∞"
    attempt_index = 0
    # 真实降级标记：压缩模型调用失败、改由聊天模型产出摘要时置 True
    # （此前恒为 False，前端"降级=False"无信息量，且掩盖了实际发生的降级）
    used_fallback = False
    while True:
        attempt_index += 1
        try:
            text, usage = await _invoke(summary_request, model_config)
            break
        except asyncio.CancelledError:
            raise
        except ContextCompactionError:
            raise
        except Exception as first_error:
            # 压缩模型失败：换当前聊天模型重试一次；同一模型则不重复尝试
            try:
                chat_config = require_default_chat_config()
            except ChatModelConfigurationError as exc:
                raise ContextCompactionError(
                    f"压缩失败且聊天模型不可用：{exc}（首次错误：{first_error}）"
                ) from first_error
            same_model = (
                str(chat_config.get("selected_provider_name") or "") == str(model_config.get("selected_provider_name") or "")
                and str(chat_config.get("selected_model_id") or "") == str(model_config.get("selected_model_id") or "")
            )
            if same_model:
                # 无第二级降级目标：本条链只有压缩模型一次调用。网络偶发
                # 空/断流在重试后大概率恢复，因此与完整链同样按配置整链
                # 重试（链间隔固定 1 秒），耗尽后才终止任务。
                if 0 < retry_max_attempts <= attempt_index:
                    raise ContextCompactionError(
                        f"上下文压缩失败（已尝试 {attempt_index} 次仍失败），"
                        f"任务终止：{first_error}"
                    ) from first_error
                logger.warning(f"压缩模型第 {attempt_index} 次调用失败"
                    f"（{first_error}），{_COMPACTION_RETRY_INTERVAL_SECONDS:g} 秒后"
                    f"重试（第 {attempt_index + 1} 次，上限 {retry_limit_label}）")
                await asyncio.sleep(_COMPACTION_RETRY_INTERVAL_SECONDS)
                continue
            retry_limit = _summary_output_token_limit(
                tool_request, chat_config,
                output_token_budget=output_token_budget,
                segment_output_limit=segment_output_limit,
            )
            retry_max_input = resolve_config_max_input_tokens(chat_config)
            retry_source_budget = max(
                256,
                retry_max_input - estimate_text_tokens(prompt) - retry_limit - 256,
            )
            retry_source = _truncate_text_to_token_budget(source_text, retry_source_budget)
            retry_request = _build_summary_request(prompt, retry_source, retry_limit, tool_request.session_id)
            try:
                text, usage = await _invoke(retry_request, chat_config)
                used_fallback = True
                break
            except asyncio.CancelledError:
                raise
            except Exception as retry_error:
                # 本条完整降级链（压缩模型 + 聊天模型重试）均失败：
                # 达到配置上限前按固定间隔整链重试，耗尽后终止任务。
                if 0 < retry_max_attempts <= attempt_index:
                    raise ContextCompactionError(
                        f"上下文压缩失败（已尝试 {attempt_index} 条完整降级链仍失败），"
                        f"任务终止：{retry_error}（首次错误：{first_error}）"
                    ) from retry_error
                logger.warning(f"压缩降级链第 {attempt_index} 次尝试失败"
                    f"（{retry_error}），{_COMPACTION_RETRY_INTERVAL_SECONDS:g} 秒后"
                    f"重试（第 {attempt_index + 1} 次，上限 {retry_limit_label}）")
                await asyncio.sleep(_COMPACTION_RETRY_INTERVAL_SECONDS)

    return SummaryBuildResult(
        text=text,
        source_was_truncated=source_was_truncated,
        used_fallback=used_fallback,
        usage=usage,
        output_token_limit=output_tokens,
    )


def _build_summary_request(
    prompt: str,
    source: str,
    output_tokens: int,
    session_id: str | None,
    *,
    parameter: dict[str, Any] | None = None,
) -> ChatLLMRequest:
    """构造压缩摘要请求；模型选择配置的 parameter 覆盖内置默认参数。

    参数优先级：model_selection.compaction_model.parameter（按压缩模型 api_type 取桶）
    > 压缩内置默认值。
    """
    if parameter is None:
        parameter = get_role_parameter("compaction_model")

    def _as_float(key: str, default: float) -> float:
        try:
            return float(parameter[key])
        except (KeyError, TypeError, ValueError):
            return default

    def _as_int(key: str, default: int) -> int:
        try:
            return int(parameter[key])
        except (KeyError, TypeError, ValueError):
            return default

    extra_body = parameter.get("extra_body")
    request = ChatLLMRequest(
        messages=[
            {"role": "system", "content": prompt},
            {"role": "user", "content": source},
        ],
        max_tokens=_as_int("max_tokens", output_tokens),
        temperature=_as_float("temperature", 0.2),
        top_p=_as_float("top_p", 1.0),
        presence_penalty=_as_float("presence_penalty", 0.0),
        stream=False,
        reasoning_effort=str(parameter.get("reasoning_effort") or "low"),
        tool_choice=None,
        parallel_tool_calls=None,
        session_id=session_id,
        use_backend_history=False,
        backend_history_rounds=0,
        usage_role="compaction",
    )
    if isinstance(extra_body, dict) and extra_body:
        request.extra_body = dict(extra_body)
    import uuid
    request.responses_context = {"scope": "compaction_model:" + uuid.uuid4().hex}
    for key in ("thinking", "output_config", "stop_sequences", "max_output_tokens", "instructions", "reasoning", "text", "responses_mode"):
        if parameter.get(key) is not None:
            setattr(request, key, parameter[key])
    if request.max_output_tokens is not None:
        request.max_output_tokens = min(request.max_output_tokens, output_tokens)
    return request


def _summary_source_round_count(summary_state: Any) -> int:
    if not isinstance(summary_state, dict):
        return 0
    try:
        return max(0, int(summary_state.get("source_round_count", 0) or 0))
    except (TypeError, ValueError):
        return 0


def _resolve_compaction_source_budget(
    tool_request: ChatLLMRequest,
    settings: ContextCompactionSettings,
) -> int:
    """为每批压缩源预留提示词和输出空间，避免静默丢掉中间轮次。

    三个约束取最小：
    1. 压缩模型窗口 × _COMPACTION_SOURCE_WINDOW_RATIO（真实调用还要减提示词/输出预留，
       0.75 会让每批白少喂约 1/6 窗口）；
    2. 窗口 − 输出上限 − 4096（保证提示词与输出放得下）；
    3. 摘要总预算 × _COMPACTION_MAX_SOURCE_OUTPUT_RATIO（保真压缩比上限：源再大，
       本批摘要输出预算也不会超过累计摘要总预算，压缩比因此有界，细节不被抹平）。
    """
    try:
        model_config = resolve_context_compaction_model_config(settings)
        model_limit = resolve_config_max_input_tokens(model_config)
        summary_budget = resolve_summary_total_budget(settings)
        output_limit = _summary_output_token_limit(
            tool_request,
            model_config,
            output_token_budget=summary_budget,
        )
    except ChatModelConfigurationError:
        model_limit = resolve_model_max_input_tokens(default=8192)
        summary_budget = max(1024, int(model_limit * settings.summary_budget_ratio))
        output_limit = min(_SUMMARY_SEGMENT_MAX_TOKENS, max(64, model_limit // 8))
    reserved = output_limit + 4096
    # 保真压缩比上限：单批源不超过"摘要总预算 × 最大压缩比"，否则该批摘要会被
    # 压得比目标压缩比更狠（细节丢失）。窗口本身更小时窗口约束自然生效。
    fidelity_bound = max(2048, summary_budget * _COMPACTION_MAX_SOURCE_OUTPUT_RATIO)
    return max(
        2048,
        min(
            int(model_limit * _COMPACTION_SOURCE_WINDOW_RATIO),
            model_limit - reserved,
            fidelity_bound,
        ),
    )


def _select_compaction_count(
    round_entries: list[dict[str, Any]],
    source_budget: int,
) -> int:
    """按压缩模型输入预算选择最早的一批轮次，至少推进一轮。"""
    total = 0
    selected = 0
    for round_entry in round_entries:
        round_tokens = max(1, estimate_text_tokens(round_entry_to_compaction_text(round_entry)))
        if selected and total + round_tokens > source_budget:
            break
        selected += 1
        total += round_tokens
    return max(1, selected) if round_entries else 0


def _concat_summary_text(
    previous_summary: Any,
    new_summary_text: str,
) -> str | None:
    """把新批摘要按分段标题拼入旧累计摘要，返回合并后的纯文本（不调用模型）。

    累计摘要与压缩模型输出都遵循同一套【标题+短条目】结构
    （parse_summary_sections / render_summary_block 互逆），因此新批内容可以
    直接本地拼接：自由文本段以空行连接、各结构化段落条目顺序追加（完全相同
    的条目去重以延缓摘要增长）。拼接结果语义等价于"继承旧摘要并吸收新增"，
    但省掉一次压缩模型调用；仅当拼接后超出摘要总预算时才回退为一次模型合并
    （把整块重新收敛压缩）。

    返回 None 表示无法走拼接路径（旧摘要为多块遗留结构、两者均无内容或合并
    结果为空），由调用方回退为模型合并。
    """
    old_normalized = normalize_context_summary(previous_summary)
    if not old_normalized:
        return None
    old_blocks = old_normalized.get("blocks") or []
    # 多块是旧版遗留结构，交给模型合并收敛为单块（_collapse 同语义）
    if len(old_blocks) > 1:
        return None
    old_block = old_blocks[0] if old_blocks else {}
    new_sections = parse_summary_sections(new_summary_text)
    lines: list[str] = []
    old_free = _to_text(old_block.get("summary"))
    new_free = _to_text(new_sections.get("summary"))
    lines.extend(part for part in (old_free, new_free) if part)
    for field, header in SUMMARY_SECTION_FIELDS:
        items: list[str] = []
        for item in (
            [str(raw).strip() for raw in (old_block.get(field) or []) if str(raw).strip()]
            + [str(raw).strip() for raw in (new_sections.get(field) or []) if str(raw).strip()]
        ):
            # 顺序保持 + 完全重复条目去重
            if item not in items:
                items.append(item)
        if items:
            lines.append(header)
            lines.extend(f"- {item}" for item in items)
    merged_text = "\n".join(lines).strip()
    if not merged_text:
        return None
    return merged_text


async def _build_cumulative_summary(
    previous_summary: Any,
    new_summary: SummaryBuildResult,
    tool_request: ChatLLMRequest,
    settings: ContextCompactionSettings,
    delta_emitter: Any = None,
    summary_budget_override: int | None = None,
) -> tuple[str, dict[str, Any]]:
    """把新摘要并入一个有界累计摘要。

    拼接优先：新旧摘要同为标准分段结构时直接本地合并，不消耗模型调用；
    仅当拼接结果超过摘要总预算（或无法拼接，如旧版多块结构）时才调用一次
    压缩模型做"继承式"收敛合并，避免旧摘要块只取最近几块。

    `delta_emitter` 透传合并调用的流式增量（仅模型合并路径需要）：合并大历史
    时这也是一次完整的模型调用，不透传会让前端在第一批摘要结束后经历数分钟
    静默，看起来像卡死；拼接路径无模型调用、无增量。
    """
    previous_text = render_context_summary(previous_summary) or ""
    usage: dict[str, Any] = {}
    if isinstance(new_summary.usage, dict):
        _merge_usage_dict(usage, new_summary.usage)
    if not previous_text:
        return new_summary.text, usage

    try:
        merged_text = _concat_summary_text(previous_summary, new_summary.text)
    except Exception as exc:
        logger.warning(f"摘要拼接合并失败，回退为模型合并：{exc}")
        merged_text = None
    # 目标模式下摘要预算收紧（见 resolve_effective_summary_budget）：累计摘要
    # 必须落在这个更小的额度内，否则压缩后历史仍接近目标上限
    summary_budget = (
        max(1024, int(summary_budget_override))
        if summary_budget_override is not None
        else resolve_effective_summary_budget(settings)
    )
    if merged_text is not None and estimate_text_tokens(merged_text) <= summary_budget:
        return merged_text, usage

    merge_result = await summarize_context_text(
        (
            "【已有累计摘要】\n"
            f"{previous_text}\n\n"
            "【新增历史摘要】\n"
            f"{new_summary.text}"
        ),
        tool_request,
        scope="累计历史摘要",
        settings=settings,
        output_token_budget=summary_budget,
        delta_emitter=delta_emitter,
    )
    if isinstance(merge_result.usage, dict):
        _merge_usage_dict(usage, merge_result.usage)
    return merge_result.text, usage


async def _collapse_existing_summary(
    summary_state: Any,
    tool_request: ChatLLMRequest,
    settings: ContextCompactionSettings,
    output_token_budget: int | None = None,
) -> tuple[str, dict[str, Any]]:
    """把旧版多摘要块迁移为累计摘要，避免历史块只取最近几块造成丢失。"""
    previous_text = render_context_summary(summary_state) or ""
    if not previous_text:
        return "", {}
    result = await summarize_context_text(
        "【已有历史摘要】\n" + previous_text,
        tool_request,
        scope="累计历史摘要",
        settings=settings,
        output_token_budget=(
            max(1024, int(output_token_budget))
            if output_token_budget is not None
            else resolve_effective_summary_budget(settings)
        ),
    )
    usage = dict(result.usage) if isinstance(result.usage, dict) else {}
    return result.text, usage


def _make_cumulative_summary_state(
    summary_text: str,
    source_round_count: int,
    recent_questions: list[str],
) -> dict[str, Any]:
    """构造新的单块累计摘要状态；原始分块事件仍保存在 JSONL 中。"""
    sections = parse_summary_sections(summary_text)
    cumulative_block = {
        **sections,
        "round_start": 1,
        "round_end": max(0, source_round_count),
    }
    return {
        **sections,
        "blocks": [cumulative_block],
        "return_blocks": 1,
        "source_round_count": max(0, source_round_count),
        "recent_questions": recent_questions,
        "recent_questions_scope": "all_history",
    }


async def _compact_session_history_local(
    session_chat_memory,
    tool_request: ChatLLMRequest,
    *,
    settings: ContextCompactionSettings | None = None,
    event_emitter: Any | None = None,
    budget_tokens: int | None = None,
    summary_budget_tokens: int | None = None,
    enforce: bool = False,
    force_all: bool = False,
    tail_rounds_limit: int | None = None,
    trigger_reason: str = "auto",
    trigger_context_tokens: int | None = None,
    trigger_threshold: int | None = None,
) -> int:
    """按统一的跨轮流程压缩已完成的旧会话轮次。

    返回本次新压缩的轮次数。`context_summary` 仍使用字典存储元数据，
    但其中的摘要正文不再要求模型输出 JSON。

    `event_emitter` 为可选的异步回调（payload: dict -> None）：
    每个 chunk 压缩开始时推送 {"role": "assistant", "context_summary": ...}，
    完成后推送 {"role": "assistant", "summary_usage": {...}}（累计摘要随 done 返回）。

    `budget_tokens` 覆盖默认预算（聊天窗口 × trigger_ratio）。手动和摘要模式使用
    摘要总预算，自动切换到更小窗口模型时也可按实际可用空间计算预算。

    `force_all` 要求本次把所有未覆盖的历史轮次都纳入累计摘要，即使它们
    当前尚未超过预算（手动压缩与首调用降级使用）。历史不再受"保留最近 N 轮"
    的轮次窗口限制：规模只由压缩阈值与历史压缩目标（target_tokens）控制，
    未压缩轮次以完整对话回传、已压缩轮次问题进入保真索引
    （见 memory.chat_history_format.split_context_window）。

    `tail_rounds_limit` 限制"保留为原始对话的最近轮次"数量上限（<=0 或 None 不限制）。
    窗口外的轮次不会进入模型上下文，因此**必须进摘要**——否则这些轮次既不在
    上下文、也未进摘要，等于静默丢失（原始数据仍在 JSONL，但模型侧失忆）。
    任务内路径按 backend_history_rounds 传入，保证"每轮要么进窗口、要么进摘要"。

    `trigger_reason` 记录本次压缩的触发来源（随 done 事件下发，供前端展示"为何
    此时压缩"）：`auto`=任务开始历史检查（历史超阈值）、`task`=任务内
    上下文检查点（当前轮轨迹推高全量超阈值，强制压缩历史）、`first_call`=首次
    调用超窗降级、`post`=任务收尾、`manual`=用户手动触发。

    `trigger_context_tokens` 为触发路径的真实规模（task/first_call 传全量上下文
    估算；auto/manual 留空由 done 事件的 before_tokens 呈现历史规模）。

    `trigger_threshold` 为触发判断的真实阈值（task 传单轮压缩阈值 = min(聊天,压缩)
    窗口 × trigger_ratio；first_call 传模型窗口；普通历史检查使用配置比例算出的阈值）。
    `token_limit` 是压缩后的历史预算，设了 target_tokens 时可能小于触发阈值。
    `budget_scope` 会随完成事件下发：普通/手动路径为 `history`；task/first_call
    为 `request_history_component`，表示这个事件只统计完整请求里的历史部分。
    """
    settings = settings or load_context_compaction_settings()
    activation_limit = resolve_context_compaction_threshold(settings)
    if budget_tokens is not None and budget_tokens > 0:
        budget_limit = max(1024, int(budget_tokens))
    else:
        budget_limit = activation_limit
    reported_trigger_threshold = trigger_threshold
    if reported_trigger_threshold is None and not enforce and not force_all:
        reported_trigger_threshold = activation_limit
    # 历史压缩目标：设了就把"历史部分"压到目标以内（与触发阈值解耦，用于压低
    # 长任务的单次输入成本）。目标只作为触发后的本批预算上限与停止条件，
    # 不能让低于触发阈值的历史提前压缩。
    target_tokens = resolve_history_target_tokens(settings)
    if target_tokens > 0:
        budget_limit = min(budget_limit, target_tokens)
        # 目标模式下摘要预算收紧（给保留的原始轮次留空间，见 resolve_effective_summary_budget）
        summary_total_budget = resolve_effective_summary_budget(settings, target_tokens)
    else:
        summary_total_budget = resolve_summary_total_budget(settings)
    if summary_budget_tokens is not None and summary_budget_tokens > 0:
        summary_total_budget = max(
            1024,
            min(summary_total_budget, int(summary_budget_tokens)),
        )
    # 历史轮次窗口（原 keep_rounds）已废弃：不再按"保留最近 N 轮"设下限，
    # 压缩量完全由预算（目标 / 可用空间）与尾部保留逻辑决定。
    keep_floor = 0
    # 与 ChatMemoryManager.get_context_messages 保持一致：估算时按同样配置回传工具结果
    history_tool_result_max_length = parse_return_length(
            load_var("HISTORY_TOOL_RESULT_RETURN_MAX_LENGTH", DEFAULT_TOOL_RESULT_RETURN_MAX_LENGTH),
            DEFAULT_TOOL_RESULT_RETURN_MAX_LENGTH,
    )
    summary_state = await session_chat_memory.get_context_summary()
    history_entries = await session_chat_memory.get_chat_history()
    round_entries = [
        entry for entry in history_entries
        if isinstance(entry, dict) and entry.get("event") == "chat_round"
    ]
    stored_source_count = _summary_source_round_count(summary_state)
    if stored_source_count > len(round_entries):
        # 摘要游标不能指向不存在的轮次；丢弃旧摘要并从完整原始历史重建。
        logger.warning("历史摘要游标超过当前轮次数，已重置累计摘要")
        summary_state = None
        stored_source_count = 0
    summarized_count = min(stored_source_count, len(round_entries))
    raw_rounds = round_entries[summarized_count:]
    # 保真问题索引：只覆盖已压缩轮次（未压缩轮次以完整对话回传，其问题不重复
    # 进入索引）；编号与累计摘要 round_start/round_end 同一体系
    recent_question_items, _raw_in_window = split_context_window(
        round_entries, summarized_count
    )
    recent_questions = [question for _number, question in recent_question_items]

    async def sync_recent_questions() -> None:
        if not isinstance(summary_state, dict):
            return
        if (
            summary_state.get("recent_questions") == recent_questions
            and summary_state.get("recent_question_numbers") == [
                number for number, _question in recent_question_items
            ]
            and summary_state.get("recent_questions_scope") == "all_history"
        ):
            return
        updated_state = dict(summary_state)
        updated_state["recent_questions"] = recent_questions
        updated_state["recent_question_numbers"] = [
            number for number, _question in recent_question_items
        ]
        updated_state["recent_questions_scope"] = "all_history"
        try:
            await session_chat_memory.update_context_summary(updated_state)
        except Exception as exc:
            # 问题索引同步失败不影响压缩结果（摘要正文与游标已落盘）：
            # update_context_summary 对写盘失败改为抛出后，这里降级为告警，
            # 避免索引同步失败把整个压缩流程拖垮
            logger.warning(f"最近问题索引同步失败（不影响压缩结果）: {exc}")

    if not raw_rounds:
        legacy_blocks = summary_state.get("blocks") if isinstance(summary_state, dict) else None
        if isinstance(legacy_blocks, list) and len(legacy_blocks) > 1:
            collapsed_text, collapsed_usage = await _collapse_existing_summary(
                summary_state,
                tool_request,
                settings,
                output_token_budget=summary_total_budget,
            )
            if collapsed_text:
                summary_state = _make_cumulative_summary_state(
                    collapsed_text,
                    summarized_count,
                    recent_questions,
                )
                try:
                    await session_chat_memory.update_context_summary(summary_state)
                except Exception as exc:
                    # 旧版多块摘要迁移失败不影响任务：迁移属优化路径，
                    # 原摘要结构仍可渲染，下次压缩再重试迁移
                    logger.warning(f"累计摘要迁移落盘失败（保留旧结构）: {exc}")
                update_history_usage = getattr(session_chat_memory, "add_history_compression_usage", None)
                if collapsed_usage and callable(update_history_usage):
                    try:
                        await update_history_usage(collapsed_usage)
                    except Exception as exc:
                        logger.warning(f"累计摘要迁移 usage 落盘失败：{exc}")
        await sync_recent_questions()
        return 0
    source_budget = _resolve_compaction_source_budget(tool_request, settings)
    compacted_rounds = 0
    while raw_rounds:
        if not force_all and len(raw_rounds) <= keep_floor:
            break
        summary_message = render_context_summary(summary_state)
        context_messages: list[dict[str, Any]] = []
        if summary_message:
            context_messages.append({"role": "system", "content": summary_message})
        for round_entry in raw_rounds:
            context_messages.extend(
                round_entry_to_context_messages(round_entry, history_tool_result_max_length)
            )
        # 本批压缩前的历史全量估算（= 触发判断的左值）：随 done 事件下发，
        # 前端压缩块显示"上下文 X → Y"，与单轮压缩口径一致——此前只显示
        # 压缩模型调用的输入量（prompt_tokens），易被误读为"触发点偏低"
        batch_before_tokens = estimate_messages_tokens(context_messages)
        # 首次历史检查只按配置的触发比例判断是否开始压缩；一旦触发，
        # 后续批次才按较小的历史目标继续压，直到达到目标或没有可压缩轮次。
        if (
            compacted_rounds == 0 and not enforce and not force_all
            and batch_before_tokens <= activation_limit
        ):
            break
        within_budget = batch_before_tokens <= budget_limit
        if not force_all and within_budget:
            break
        # 尾部保留轮次（本批不进摘要、原样回传的最近若干轮）：只有"按预算保留
        # 窗口"的自动路径需要它。force_all 的语义是把**全部**未覆盖轮次纳入
        # 累计摘要（尾部轮次下一批同样要压），此时再做尾部保留只起拆批作用——
        # 一次能吃满的批被切成"大尾巴 + 小批"，每轮触发多打一次压缩调用。
        tail_retained = 0
        if force_all:
            summarize_count = _select_compaction_count(raw_rounds, source_budget)
        else:
            # summary_total_budget 已在循环外按目标模式解析（含收紧逻辑），
            # 此处不再重复解析：重复解析会丢掉目标模式的收紧值
            tail_cap = tail_rounds_limit if (tail_rounds_limit or 0) > 0 else None
            summary_head_tokens = (
                estimate_messages_tokens(context_messages[:1]) if summary_message else 0
            )

            def _select_tail(usable_budget: int, hard_limit: int | None = None) -> list[dict[str, Any]]:
                """在 usable_budget 内从最新往回挑可原样保留的轮次（最旧在前）。

                `hard_limit`（目标模式传历史目标）只影响"最新一轮放不下时"的取舍：
                该轮自身不超过硬上限就仍保留（模型能看到最近一轮原文），超过则一并
                进摘要——否则单轮超过目标时会永远压不下来。
                """
                picked: list[dict[str, Any]] = []
                used = summary_head_tokens
                for entry in reversed(raw_rounds):
                    if tail_cap is not None and len(picked) >= tail_cap:
                        break
                    entry_tokens = estimate_messages_tokens(
                        round_entry_to_context_messages(entry, history_tool_result_max_length)
                    )
                    if picked:
                        if used + entry_tokens > usable_budget:
                            break
                    elif hard_limit is not None and used + entry_tokens > hard_limit:
                        # 目标模式：最新一轮本身就超过历史目标 → 不保留，交给摘要
                        break
                    picked.append(entry)
                    used += entry_tokens
                picked.reverse()
                return picked

            # 尾部保留必须给"新摘要"留位置：被压缩的轮次会变成一段摘要重新回到
            # 历史里，若按完整 budget_limit 保留尾部，压缩后 tail + 新摘要 仍可能
            # 超预算 → 立刻再触发一次小批压缩（多一次模型调用、且这批很小）。
            # 因此按"新摘要预估长度"迭代收窄可用预算（最多 3 轮，通常 2 轮收敛）。
            tail_hard_limit = target_tokens if target_tokens > 0 else None
            usable_budget = budget_limit
            tail_rounds = _select_tail(usable_budget, tail_hard_limit)
            for _ in range(2):
                if len(tail_rounds) >= len(raw_rounds):
                    break
                pending = raw_rounds[: len(raw_rounds) - len(tail_rounds)]
                pending_tokens = sum(
                    estimate_text_tokens(round_entry_to_compaction_text(entry))
                    for entry in pending
                )
                reserved = _batch_summary_output_budget(pending_tokens, summary_total_budget)
                narrowed = max(2048, budget_limit - reserved)
                if narrowed >= usable_budget:
                    break
                usable_budget = narrowed
                tail_rounds = _select_tail(usable_budget, tail_hard_limit)
            if len(tail_rounds) >= len(raw_rounds):
                break
            summarize_count = len(raw_rounds) - len(tail_rounds)
            tail_retained = len(tail_rounds)
            # 每批压缩量同时受历史目标预算和压缩模型输入预算约束
            summarize_count = min(summarize_count, len(raw_rounds) - keep_floor)
            summarize_count = min(
                summarize_count, _select_compaction_count(raw_rounds, source_budget)
            )
        if summarize_count <= 0:
            break
        chunk_rounds = raw_rounds[:summarize_count]
        parts: list[str] = []
        for index, round_entry in enumerate(chunk_rounds, start=1):
            parts.append(f"【待压缩历史轮次 {index}】\n{round_entry_to_compaction_text(round_entry)}")
        chunk_source = "\n\n".join(parts)
        chunk_source_tokens = estimate_text_tokens(chunk_source)
        # 保真压缩比：本批摘要输出预算按源规模推导（上限 = 累计摘要总预算，
        # 目标模式下为收紧后的预算），避免"批越吃越大、摘要长度却封顶"。
        batch_output_limit = _batch_summary_output_budget(
            chunk_source_tokens, summary_total_budget
        )
        # 压缩模型思考/正文增量 -> phase="delta" 事件（仅实时推送，不落盘）
        session_delta_emitter = None
        if event_emitter is not None:

            async def _emit_session_delta(delta: dict[str, Any]) -> None:
                await event_emitter({
                    "event": "context_compaction",
                    "scope": "session",
                    "phase": "delta",
                    **delta,
                })

            session_delta_emitter = _emit_session_delta
        if event_emitter is not None:
            try:
                await event_emitter({
                    "event": "context_compaction",
                    "scope": "session",
                    "phase": "start",
                    "role": "assistant",
                    "before_tokens": batch_before_tokens,
                    "token_limit": budget_limit,
                    "trigger_reason": trigger_reason,
                    "budget_scope": ("request_history_component" if trigger_reason in {"task", "first_call"} else "history"),
                    **({"trigger_context_tokens": int(trigger_context_tokens)} if trigger_context_tokens is not None else {}),
                    **({"trigger_threshold": int(reported_trigger_threshold)} if reported_trigger_threshold is not None else {}),
                    **({"target_tokens": target_tokens} if target_tokens > 0 else {}),
                    "context_summary": (
                        f"【上下文摘要】（即将压缩 {len(chunk_rounds)} 个旧轮次）\n"
                        f"{_truncate_text_to_token_budget(chunk_source, _COMPACTION_EVENT_EXCERPT_TOKEN_BUDGET)}"
                    ),
                })
            except Exception as exc:
                logger.warning(f"跨轮压缩开始事件推送失败：{exc}")
        # 压缩调用链路自带可配置重试（summarize_context_text 内部整链循环）；
        # 耗尽抛 ContextCompactionError——失败不落盘任何摘要（update_context_summary
        # 只在成功路径执行），在此补发 aborted 闭合 start 事件。
        try:
            summary_result = await summarize_context_text(
                chunk_source,
                tool_request,
                scope="跨轮会话历史",
                settings=settings,
                output_token_budget=summary_total_budget,
                segment_output_limit=batch_output_limit,
                delta_emitter=session_delta_emitter,
            )
        except asyncio.CancelledError:
            # 任务中断（客户端断开等）：不补 aborted，交由既有孤儿 start
            # 标记机制在下一次请求开始时统一收尾。
            raise
        except Exception as last_error:
            # 压缩失败：补发 aborted 使 start 有闭合事件（前端据此把压缩块
            # 标记为失败态），否则 JSONL 会遗留"永远转圈"的孤儿 start 行。
            if event_emitter is not None:
                try:
                    await event_emitter({
                        "event": "context_compaction",
                        "scope": "session",
                        "phase": "aborted",
                        "role": "assistant",
                        "reason": "compaction_failed",
                        "error": str(last_error)[:500],
                    })
                except Exception as emit_exc:
                    logger.warning(f"跨轮压缩中止事件推送失败：{emit_exc}")
            if compacted_rounds > 0:
                logger.info(f"本批跨轮压缩失败，此前已成功压缩 {compacted_rounds} 轮"
                    "（游标与累计摘要已落盘，重试将从剩余轮次继续）")
                # 把进度附加进异常文案：手动压缩等调用方能把"部分成功"
                # 传达给用户，避免"摘要已生成却整体报错"的困惑。
                last_error.args = (
                    f"{last_error}（此前已成功压缩 {compacted_rounds} 轮并写入累计摘要，"
                    "重试将从剩余轮次继续）",
                )
            raise
        previous_count = _summary_source_round_count(summary_state)
        try:
            cumulative_text, cumulative_usage = await _build_cumulative_summary(
                summary_state,
                summary_result,
                tool_request,
                settings,
                delta_emitter=session_delta_emitter,
                summary_budget_override=summary_total_budget,
            )
            summary_state = _make_cumulative_summary_state(
                cumulative_text,
                previous_count + len(chunk_rounds),
                recent_questions,
            )
            await session_chat_memory.update_context_summary(summary_state)
        except asyncio.CancelledError:
            # 任务中断（客户端断开等）：不补 aborted，交由既有孤儿 start
            # 标记机制在下一次请求开始时统一收尾。
            raise
        except Exception as exc:
            # 合并累计摘要（第二次模型调用）或落盘失败：同样补发 aborted，
            # 保证 start 总有闭合事件；本批未写入任何摘要（update 在异常点之后）。
            last_error = exc
            if event_emitter is not None:
                try:
                    await event_emitter({
                        "event": "context_compaction",
                        "scope": "session",
                        "phase": "aborted",
                        "role": "assistant",
                        "reason": "compaction_failed",
                        "error": str(exc)[:500],
                    })
                except Exception as emit_exc:
                    logger.warning(f"跨轮压缩中止事件推送失败：{emit_exc}")
            if compacted_rounds > 0:
                exc.args = (
                    f"{exc}（此前已成功压缩 {compacted_rounds} 轮并写入累计摘要，"
                    "重试将从剩余轮次继续）",
                )
            raise
        if cumulative_usage:
            update_history_usage = getattr(session_chat_memory, "add_history_compression_usage", None)
            if callable(update_history_usage):
                try:
                    await update_history_usage(cumulative_usage)
                except Exception as exc:
                    logger.warning(f"跨轮压缩 usage 落盘失败：{exc}")
        # 本批压缩后的历史估算（新累计摘要 + 剩余未压缩轮次）：done 事件携带
        # 前后对比（口径 = 触发判断的历史部分，不含系统提示/当前轮/工具定义）
        after_summary_message = render_context_summary(summary_state)
        after_context_messages: list[dict[str, Any]] = []
        if after_summary_message:
            after_context_messages.append({"role": "system", "content": after_summary_message})
        for round_entry in raw_rounds[summarize_count:]:
            after_context_messages.extend(
                round_entry_to_context_messages(round_entry, history_tool_result_max_length)
            )
        batch_after_tokens = estimate_messages_tokens(after_context_messages)
        if event_emitter is not None:
            try:
                chunk_usage: dict[str, Any] = {}
                if cumulative_usage:
                    chunk_usage.update(cumulative_usage)
                chunk_usage.update({
                    "compressed_rounds": len(chunk_rounds),
                    "fallback": summary_result.used_fallback,
                    "cumulative": True,
                })
                # 批次口径可见化（P2-1）：本批实际喂入压缩模型的源规模、批源预算、
                # 被保留为尾部的轮次数与单段输出上限。此前只显示 before/after（历史
                # 整体规模），无法核对"这批到底吃了多少、是否被截断"。
                batch_diagnostics: dict[str, Any] = {
                    "batch_source_tokens": chunk_source_tokens,
                    "source_budget": source_budget,
                    "tail_rounds": tail_retained,
                    "source_was_truncated": bool(summary_result.source_was_truncated),
                    "source_was_chunked": bool(summary_result.source_was_chunked),
                    "source_chunk_count": int(summary_result.source_chunk_count or 1),
                }
                if summary_result.output_token_limit:
                    batch_diagnostics["output_token_limit"] = int(summary_result.output_token_limit)
                if summary_result.source_was_truncated:
                    # 单批源超过压缩模型输入预算：头尾保留、中段丢弃。属于保真
                    # 风险（该批中段细节未进入摘要），显式提示便于前端与排查。
                    batch_diagnostics["warnings"] = ["batch_source_truncated"]
                    logger.warning(f"本批压缩源 {chunk_source_tokens} tokens 超过输入预算 "
                        f"{source_budget}，已头尾截断（中段内容未进入摘要）")
                await event_emitter({
                    "event": "context_compaction",
                    "scope": "session",
                    "phase": "done",
                    "role": "assistant",
                    # 累计摘要全文随 done 事件推送并落盘，刷新后仍可完整回放
                    "summary_text": cumulative_text,
                    "summary_usage": chunk_usage,
                    # 触发时的历史规模与压缩后的历史规模（前端显示"上下文 X → Y"；
                    # 与单轮压缩同口径，供用户核对触发点是否符合配置阈值）
                    "before_tokens": batch_before_tokens,
                    "after_tokens": batch_after_tokens,
                    # 本批压缩后的历史预算；目标模式下可小于实际触发阈值。
                    "token_limit": budget_limit,
                    # before/after/token_limit 对 session 事件始终统计历史部分。
                    # task/first_call 的预算是完整请求扣除固定内容后的历史可用额度。
                    "budget_scope": (
                        "request_history_component"
                        if trigger_reason in {"task", "first_call"}
                        else "history"
                    ),
                    **({"target_tokens": target_tokens} if target_tokens > 0 else {}),
                    # 触发来源：auto=任务开始自动 / task=任务内检查点 /
                    # first_call=首调用超窗降级 / post=任务收尾 / manual=手动
                    "trigger_reason": trigger_reason,
                    # 触发路径的真实规模（task/first_call 为全量上下文估算，
                    # 供前端展示"全量上下文 X > 阈值 Z"的触发依据）
                    **({"trigger_context_tokens": int(trigger_context_tokens)}
                       if trigger_context_tokens is not None else {}),
                    # 触发判断的真实阈值；前端与本批预算分别展示。
                    **({"trigger_threshold": int(reported_trigger_threshold)}
                       if reported_trigger_threshold is not None else {}),
                    # 批次诊断字段（P2-1）：本批源规模/批源预算/尾部保留轮次/
                    # 单段输出上限/是否发生源截断，前端可据此核对压缩比与保真度
                    **batch_diagnostics,
                })
            except Exception as exc:
                logger.warning(f"跨轮压缩完成事件推送失败：{exc}")
        raw_rounds = raw_rounds[summarize_count:]
        compacted_rounds += summarize_count
        # 游标推进后按新游标重算保真问题索引（只覆盖已压缩轮次，
        # 未压缩轮次的问题不重复进入索引）
        recent_question_items, _raw_in_window = split_context_window(
            round_entries, _summary_source_round_count(summary_state)
        )
        recent_questions = [question for _number, question in recent_question_items]
        logger.info(f"已压缩 {len(chunk_rounds)} 个旧会话轮次"
            f"（累计 {summary_state['source_round_count']}，累计摘要 1 块，"
            f"降级={summary_result.used_fallback}）")
    await sync_recent_questions()
    return compacted_rounds


def _find_current_round_start(messages: list[dict[str, Any]]) -> int | None:
    # 内部“继续”提示不应取代原始用户问题，优先定位最后一条非内部 user 消息。
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        if not message.get("_internal"):
            return index
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if isinstance(message, dict) and message.get("role") == "user":
            return index
    return None


def _has_tool_trace(messages: list[dict[str, Any]]) -> bool:
    return any(
        isinstance(message, dict)
        and (message.get("role") == "tool" or bool(message.get("tool_calls")))
        for message in messages
    )


def _count_tool_result_messages(messages: list[dict[str, Any]]) -> int:
    """统计消息中的工具结果数量，用作单轮压缩的逻辑游标。"""
    return sum(
        1 for message in messages
        if isinstance(message, dict) and message.get("role") == "tool"
    )


def _split_previous_round_summaries(
    prefix: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """从消息前缀中拆出本轮已生成的摘要块与其余消息。

    返回 (retained, blocks)：blocks 每项为 {"content": 摘要文本, "index": 覆盖游标}，
    按时间顺序排列（最老在前）；提取时去掉“【本轮已执行工具摘要】”渲染前缀，
    只保留纯摘要正文。旧格式标记消息没有游标字段时 index 记 0。
    """
    retained: list[dict[str, Any]] = []
    blocks: list[dict[str, Any]] = []
    for message in prefix:
        if (
            isinstance(message, dict)
            and message.get(_ROUND_SUMMARY_MARKER) == _ROUND_SUMMARY_SCOPE
        ):
            text = _to_text(message.get("content"))
            if text.startswith("【本轮已执行工具摘要】"):
                text = text[len("【本轮已执行工具摘要】"):].lstrip("\n").strip()
            if not text:
                continue
            try:
                block_index = int(message.get(_ROUND_SUMMARY_INDEX_MARKER, 0) or 0)
            except (TypeError, ValueError):
                block_index = 0
            blocks.append({"content": text, "index": max(0, block_index)})
            continue
        retained.append(message)
    return retained, blocks


def _round_messages_to_compaction_text(
    previous_summaries: list[str],
    messages: list[dict[str, Any]],
) -> str:
    tool_names_by_call_id: dict[str, str] = {}
    for message in messages:
        if not isinstance(message, dict):
            continue
        for tool_call in message.get("tool_calls") or []:
            if not isinstance(tool_call, dict):
                continue
            call_id = _to_text(tool_call.get("id"))
            function_info = tool_call.get("function")
            tool_name = function_info.get("name") if isinstance(function_info, dict) else ""
            if call_id and tool_name:
                tool_names_by_call_id[call_id] = str(tool_name)
    lines: list[str] = []
    if previous_summaries:
        lines.append("【此前本轮摘要】")
        lines.extend(previous_summaries)
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        raw_content = message.get("content")
        # 原生文件/媒体部件只以可回读占位进入压缩文本，不能 JSON 序列化
        # 多模态列表，否则 file_data/base64 会被当作普通文本发给压缩模型。
        content = (
            content_part_to_text(raw_content)
            if isinstance(raw_content, list)
            else _to_text(raw_content)
        )
        if role == "user" and content:
            lines.append(f"【用户】{content}")
        elif role == "assistant":
            if content:
                lines.append(f"【助手】{content}")
            for tool_call in message.get("tool_calls") or []:
                tool_line = format_tool_call_history_line(tool_call)
                if tool_line:
                    lines.append(tool_line)
        elif role == "tool":
            call_id = _to_text(message.get("tool_call_id"))
            tool_name = (
                tool_names_by_call_id.get(call_id)
                or _to_text(message.get("_tool_name"))
                or _to_text(message.get("name"))
                or "未知工具"
            )
            if content:
                lines.append(f"【工具结果：{tool_name}】\n{content}")
    return "\n\n".join(lines) or "本轮未能提取到可压缩的文本。"


async def _compact_active_round_local(
    messages: list[dict[str, Any]],
    tool_request: ChatLLMRequest,
    *,
    settings: ContextCompactionSettings | None = None,
    compression_index: int | None = None,
    event_emitter: Any | None = None,
    enforce_target: bool = False,
    full_request_target: int | None = None,
) -> RoundContextCompactionResult:
    """在下一次模型调用前压缩当前任务已执行的工具轨迹。

    仅在至少包含一次工具调用/工具结果时替换轨迹，避免破坏正常聊天消息顺序。
    当前用户问题会被保留；本轮摘要按段累积为一个累计摘要块（每段先压缩新轨迹，
    再与旧摘要合并）。返回的累计摘要文本与 `compress_index` 会随 done 事件写入当前
    `chat_round.events`，供后续历史重建跳过已覆盖轨迹。

    `enforce_target` 表示同一轮已触发任务内压缩：此时按完整请求余量压缩本轮摘要，
    与刚压缩过的历史部分共用用户设置的目标。

    `full_request_target`：调用方已把「用户历史目标 + 不可压缩的固定开销」换算成
    完整请求目标时传入。用户目标的语义是「历史部分预算」，不能直接拿去与
    完整请求估算（before_tokens）比较——那样 target=60000 永远小于 system+tools，
    导致 target_reduction_needed 恒真、每轮都多压一次。

    `event_emitter` 为可选的异步回调（payload: dict -> None）：
    压缩开始时推送 {"role": "assistant", "compress_context": ...}，
    压缩完成后推送 {"role": "assistant", "compress_usage": {...}}，
    累计摘要合并不单独推送事件，合并后的摘要随 done 事件返回。
    """
    settings = settings or load_context_compaction_settings()
    original_messages = list(messages)
    # 发送口径：与 copy_for_request 的实际请求一致（历史思考不回传），
    # 避免长任务思考全文虚高估算导致提前触发（记录值即含虚高）
    before_tokens = estimate_send_context_tokens(original_messages, tool_request.tools)
    token_limit = resolve_context_compaction_threshold(settings)
    if enforce_target and full_request_target is not None and full_request_target > 0:
        # 用调用方换算好的完整请求目标（历史预算 + 固定开销），避免把
        # 「历史部分预算」误当完整请求目标而与 before_tokens 直接比较。
        target_tokens = int(full_request_target)
    else:
        target_tokens = resolve_history_target_tokens(settings) if enforce_target else 0
    target_reduction_needed = target_tokens > 0 and before_tokens > target_tokens
    if (token_limit <= 0 or before_tokens <= token_limit) and not target_reduction_needed:
        return RoundContextCompactionResult(
            messages=original_messages,
            triggered=False,
            before_tokens=before_tokens,
            after_tokens=before_tokens,
        )
    round_start = _find_current_round_start(original_messages)
    if round_start is None:
        logger.warning("当前请求没有 user 消息，跳过单轮上下文压缩")
        return RoundContextCompactionResult(
            messages=original_messages,
            triggered=False,
            before_tokens=before_tokens,
            after_tokens=before_tokens,
        )
    active_messages = original_messages[round_start:]
    if not _has_tool_trace(active_messages):
        return RoundContextCompactionResult(
            messages=original_messages,
            triggered=False,
            before_tokens=before_tokens,
            after_tokens=before_tokens,
        )
    # 防空转：before_tokens 是全量上下文（含历史）。若超窗主要来自历史而非本轮轨迹
    # （本轮轨迹不足阈值一半），本轮压缩压不掉历史，只会空转消耗压缩模型调用；
    # 此类场景留给跨轮压缩（按轮数 > keep_rounds 触发）与首调用预算检查处理。
    active_tokens = estimate_send_context_tokens(active_messages)
    if active_tokens <= max(256, token_limit // 2) and not target_reduction_needed:
        logger.info(f"单轮上下文压缩跳过：本轮轨迹 {active_tokens} tokens 未达阈值一半"
            f"（{token_limit}），超窗主要来自历史上下文")
        return RoundContextCompactionResult(
            messages=original_messages,
            triggered=False,
            before_tokens=before_tokens,
            after_tokens=before_tokens,
        )
    retained_prefix, previous_blocks = _split_previous_round_summaries(
        original_messages[:round_start]
    )
    preserved_user_messages = [
        message for message in active_messages
        if isinstance(message, dict) and message.get("role") == "user"
    ]
    # 计划状态保留在真实工具返回中；把这组配对记录计入固定预算，
    # 避免先压缩、请求前恢复计划后又把上下文推过目标。
    preserved_todo_messages = latest_todo_exchanges(active_messages)
    if not preserved_user_messages:
        return RoundContextCompactionResult(
            messages=original_messages,
            triggered=False,
            before_tokens=before_tokens,
            after_tokens=before_tokens,
        )
    # 旧格式可能包含多个本轮摘要块；先合并为一个结构化累计摘要状态再交由
    # 统一合并逻辑处理（拼接优先 / 超预算才模型合并）。自由文本与各分段条目
    # 分别归并，避免同一内容既进正文又进结构化字段导致渲染重复。
    previous_sections_list = [
        parse_summary_sections(_to_text(block.get("content")))
        for block in previous_blocks
        if _to_text(block.get("content"))
    ]
    previous_summary = None
    if previous_sections_list:
        free_parts = [
            _to_text(sections.get("summary"))
            for sections in previous_sections_list
            if _to_text(sections.get("summary"))
        ]
        merged_sections: dict[str, Any] = {
            "summary": "\n\n".join(free_parts).strip(),
        }
        for field, _header in SUMMARY_SECTION_FIELDS:
            items: list[str] = []
            for sections in previous_sections_list:
                for raw in sections.get(field) or []:
                    item = str(raw).strip()
                    if item and item not in items:
                        items.append(item)
            merged_sections[field] = items
        previous_summary = (
            merged_sections
            if merged_sections["summary"] or any(
                merged_sections.get(field) for field, _ in SUMMARY_SECTION_FIELDS
            )
            else None
        )
    blocks: list[dict[str, Any]] = []
    # 历史目标模式下，任务内压缩还要为固定前缀和当前用户问题留预算，
    # 使历史摘要与本轮工具轨迹摘要合起来尽量不超过完整请求目标。
    summary_budget = resolve_effective_summary_budget(settings)
    if target_reduction_needed:
        fixed_tokens = (
            estimate_send_context_tokens(retained_prefix, tool_request.tools)
            + estimate_send_context_tokens(preserved_user_messages)
            + estimate_send_context_tokens(preserved_todo_messages)
        )
        remaining_target = max(1024, target_tokens - fixed_tokens - 64)
        summary_budget = max(1024, min(summary_budget, remaining_target))
    merged_usage: dict[str, Any] = {}
    compaction_source = _round_messages_to_compaction_text([], active_messages)
    # 压缩模型思考/正文增量 -> phase="delta" 事件（仅实时推送，不落盘）
    round_delta_emitter = None
    if event_emitter is not None:

        async def _emit_round_delta(delta: dict[str, Any]) -> None:
            await event_emitter({
                "event": "context_compaction",
                "scope": "round",
                "phase": "delta",
                **delta,
            })

        round_delta_emitter = _emit_round_delta
    if event_emitter is not None:
        try:
            await event_emitter({
                "event": "context_compaction",
                "scope": "round",
                "phase": "start",
                "role": "assistant",
                "compress_context": (
                    "【上下文摘要】\n"
                    f"{_truncate_text_to_token_budget(compaction_source, _COMPACTION_EVENT_EXCERPT_TOKEN_BUDGET)}"
                ),
            })
        except Exception as exc:
            logger.warning(f"单轮压缩开始事件推送失败：{exc}")
    summary_result = await summarize_context_text(
        compaction_source,
        tool_request,
        scope="单轮工具执行上下文",
        settings=settings,
        output_token_budget=summary_budget,
        delta_emitter=round_delta_emitter,
    )
    try:
        resolved_compression_index = int(compression_index)
    except (TypeError, ValueError):
        resolved_compression_index = 0
    if resolved_compression_index <= 0:
        resolved_compression_index = _count_tool_result_messages(active_messages)
    previous_max_index = max((int(block.get("index") or 0) for block in previous_blocks), default=0)
    resolved_compression_index = max(resolved_compression_index, previous_max_index)
    cumulative_text, cumulative_usage = await _build_cumulative_summary(
        previous_summary,
        summary_result,
        tool_request,
        settings,
        summary_budget_override=summary_budget if target_reduction_needed else None,
    )
    blocks = [{
        "content": cumulative_text,
        "index": resolved_compression_index,
    }]
    summary_messages: list[dict[str, Any]] = [{
        "role": "system",
        "content": f"【本轮已执行工具摘要】\n{cumulative_text}",
        _ROUND_SUMMARY_MARKER: _ROUND_SUMMARY_SCOPE,
        _ROUND_SUMMARY_INDEX_MARKER: resolved_compression_index,
    }]
    # 兼容部分只接受“system 消息位于开头”的 Chat Completions 实现：
    # 将临时摘要插入所有前导 system 消息之后，而不是插在旧 assistant 与当前 user 之间。
    leading_system_count = 0
    for message in retained_prefix:
        if not isinstance(message, dict) or message.get("role") != "system":
            break
        leading_system_count += 1
    compacted_messages = (
        retained_prefix[:leading_system_count]
        + summary_messages
        + retained_prefix[leading_system_count:]
        + preserved_user_messages
        + preserved_todo_messages
    )
    after_tokens = estimate_send_context_tokens(compacted_messages, tool_request.tools)
    merged_usage.update(cumulative_usage)
    summary_text = cumulative_text
    logger.info(f"单轮工具上下文已压缩：{before_tokens} -> {after_tokens} tokens"
        f"（阈值 {token_limit}，目标 {target_tokens or '未启用'}，摘要预算 {summary_budget}，"
        f"累计块 1，降级={summary_result.used_fallback}）")
    if event_emitter is not None:
        try:
            usage_payload: dict[str, Any] = {}
            if cumulative_usage:
                usage_payload.update(cumulative_usage)
            usage_payload.update({
                "before_tokens": before_tokens,
                "after_tokens": after_tokens,
                **({"target_tokens": target_tokens} if target_reduction_needed else {}),
                "fallback": summary_result.used_fallback,
                "block_count": 1,
                "cumulative": True,
                # 批次口径可见化（P2-1）：本轮实际喂入压缩模型的源规模、
                # 单段输出上限与是否发生源截断（此前只能看到全量上下文 before/after）
                "batch_source_tokens": estimate_text_tokens(compaction_source),
                "source_was_truncated": bool(summary_result.source_was_truncated),
                "source_was_chunked": bool(summary_result.source_was_chunked),
                "source_chunk_count": int(summary_result.source_chunk_count or 1),
                **({"output_token_limit": int(summary_result.output_token_limit)}
                   if summary_result.output_token_limit else {}),
            })
            if summary_result.source_was_truncated:
                usage_payload["warnings"] = ["batch_source_truncated"]
            # 摘要全文随 done 事件推送并落盘（同一 payload），前端刷新后仍可在
            # 压缩块中回放摘要正文；思考过程只在 delta 阶段实时展示、不落盘。
            await event_emitter({
                "event": "context_compaction",
                "scope": "round",
                "phase": "done",
                "role": "assistant",
                "before_tokens": before_tokens,
                "after_tokens": after_tokens,
                **({"target_tokens": target_tokens} if target_reduction_needed else {}),
                # 触发阈值（min(聊天,压缩)窗口 × trigger_ratio）：前端显示"触发阈值 X"，
                # 供用户核对触发点是否符合配置（before_tokens > token_limit 才触发）
                "token_limit": token_limit,
                "budget_scope": "full_request",
                "compress_index": resolved_compression_index,
                "block_count": 1,
                "summary_text": cumulative_text,
                "compress_usage": usage_payload,
            })
        except Exception as exc:
            logger.warning(f"单轮压缩完成事件推送失败：{exc}")
    return RoundContextCompactionResult(
        messages=compacted_messages,
        triggered=True,
        before_tokens=before_tokens,
        after_tokens=after_tokens,
        used_fallback=summary_result.used_fallback,
        summary_text=summary_text,
        summary_blocks=blocks,
        compress_index=resolved_compression_index,
        usage=merged_usage or summary_result.usage,
    )


async def compact_session_history_if_needed(session_chat_memory, tool_request, **kwargs):
    from .history_summary_repair import repair_history_summary_if_needed
    await repair_history_summary_if_needed(session_chat_memory, tool_request,
        settings=kwargs.get("settings"), event_emitter=kwargs.get("event_emitter"))
    from .responses_compaction import coordinate
    config = _wire_compaction_config(tool_request)
    emitter = kwargs.pop("event_emitter", None)
    view_factory = getattr(session_chat_memory, "get_context_compaction_view", None)
    local_memory = view_factory() if callable(view_factory) else session_chat_memory
    async def local(emit):
        return await _compact_session_history_local(local_memory, tool_request, event_emitter=emit, **kwargs)
    if local_memory is not session_chat_memory:
        # 历史重发只压缩可见前缀；不能使用含未来轮次的远端窗口或改写全会话摘要。
        async def emit_prefix(payload):
            await emitter({**payload, "history_prefix_rounds": local_memory.cutoff - 1})
        return await local(emit_prefix if emitter is not None else None)
    return await coordinate(local, tool_request, config, emitter=emitter,
                            manual=kwargs.get("trigger_reason") == "manual", manager=session_chat_memory)


async def compact_active_round_context_if_needed(messages, tool_request, **kwargs):
    from .responses_compaction import coordinate
    config = _wire_compaction_config(tool_request)
    emitter = kwargs.pop("event_emitter", None)
    manager = kwargs.pop("responses_manager", None)
    if normalize_api_type(config.get("apiType")) == "responses":
        from .chat_runtime import build_request_messages, copy_for_request
        tool_request.messages = build_request_messages(copy_for_request(messages, api_type="responses"))
    async def local(emit):
        return await _compact_active_round_local(messages, tool_request, event_emitter=emit, **kwargs)
    return await coordinate(local, tool_request, config, emitter=emitter, manager=manager)


def _wire_compaction_config(request):
    if request.protocol_config:
        return request.protocol_config
    if request.wire_protocol:
        return {"apiType": request.wire_protocol}
    try:
        return require_default_chat_config()
    except ChatModelConfigurationError:
        # The local implementation resolves/validates its model only when a
        # compaction is actually necessary, preserving existing lazy behavior.
        return {}
