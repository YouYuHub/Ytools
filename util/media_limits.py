"""Shared model request limits for media and native documents, across input tools.

Parsed document text is not a native file part and does not consume these quotas.
Limits are configured or learned from explicit supplier errors.
"""
import copy
import re
import time
from collections import OrderedDict
from threading import Lock

_cache = OrderedDict()
_lock = Lock()
_TTL = 3600
_PART_KINDS = {'image_url': 'image', 'image': 'image', 'video_url': 'video', 'input_audio': 'audio', 'file': 'document', 'input_file': 'document', 'document': 'document'}


def _key(config):
    return (config.get('url'), config.get('selected_provider_name'), config.get('selected_model_id'),
            str(config.get('apiType') or 'chat_completions').strip().casefold().replace('-', '_'))


def get_media_limits(config):
    config = config or {}
    selected = config.get('selected_model') or {}
    if not isinstance(selected, dict):
        selected = {}
    configured = config.get('media_limits', config.get('mediaLimits', selected.get('mediaLimits', {})))
    limits = {k: v for k, v in configured.items() if k in {'total', *set(_PART_KINDS.values())}
              and isinstance(v, int) and not isinstance(v, bool) and v >= 0} if isinstance(configured, dict) else {}
    if str(config.get('apiType') or '').strip().casefold() in {'messages', 'responses'}:
        limits.update(audio=0, video=0)
    with _lock:
        cached = _cache.get(_key(config))
        if cached and time.monotonic() - cached[0] < _TTL:
            for kind, limit in cached[1].items():
                limits[kind] = min(limits.get(kind, limit), limit)
    return limits


def limit_media_messages(messages, config):
    """Return request copy; preserve tools/text and prefer most recently read media.

    Omitted parts become text; aligned injection keys therefore remain re-readable.
    No data URLs are included in placeholders or notices.
    """
    limits = get_media_limits(config)
    if not limits:
        return messages, 0
    result = copy.deepcopy(messages)
    used = {}; total = 0; dropped = 0
    def limit_parts(content):
        nonlocal total, dropped
        # Retain the first item of the newest read batch, rather than its last item.
        for index, part in enumerate(content):
            kind = _PART_KINDS.get(part.get('type')) if isinstance(part, dict) else None
            if not isinstance(part, dict):
                continue
            if kind and (used.get(kind, 0) >= limits.get(kind, float('inf')) or total >= limits.get('total', float('inf'))):
                content[index] = {'type': 'text', 'text': f'[未发送 {kind}：当前模型的单次请求媒体配额已满或不支持该类型；需要时请单独重新读取，配额为 0 时需更换支持该类型的模型。]'}
                dropped += 1
                continue
            if kind:
                used[kind] = used.get(kind, 0) + 1
                total += 1
            if part.get('type') == 'tool_result' and isinstance(part.get('content'), list):
                limit_parts(part['content'])
            elif part.get('type') == 'document':
                source = part.get('source') or {}
                if source.get('type') == 'content' and isinstance(source.get('content'), list):
                    limit_parts(source['content'])

    for message in reversed(result):
        content = message.get('content') if isinstance(message, dict) else None
        if isinstance(content, list):
            limit_parts(content)
    # A cached quota must not alter text-only retries, or repeatedly append the
    # same notice to an already corrected request with partial response history.
    if not total and not dropped:
        return messages, 0
    note = '当前供应商/模型的单次请求媒体限制：' + '，'.join(f'{k}≤{v}' for k, v in limits.items())
    note += '。数量为 1 的类型请每次只读取一个；未发送内容不得当作已看过。新读取媒体可能替换旧媒体，请先记录已读取内容。'
    if not any(message.get('content') == note for message in result if isinstance(message, dict)):
        result.append({'role': 'user', 'content': note})
    return result, dropped


def learn_media_limit(error, messages, config):
    """Only retry deterministic media-count errors when the resulting request changes."""
    match = re.search(r'at most\s+(\d+)\s+(image|video|audio|document|file|media)(?:\(s\)|s)?\b', str(error), re.I)
    if not match:
        return False
    limit = int(match[1]); kind = match[2].lower()
    kind = {'media': 'total', 'file': 'document'}.get(kind, kind)
    current = get_media_limits(config)
    if kind in current and limit >= current[kind]:
        return False
    trial = dict(current, **{kind: limit})
    # Check against a configuration without cached limits for this model.
    trial_config = {'url': '__trial__', 'media_limits': trial}
    _, dropped = limit_media_messages(messages, trial_config)
    if not dropped:
        return False
    with _lock:
        _cache[_key(config)] = (time.monotonic(), trial)
        _cache.move_to_end(_key(config))
        while len(_cache) > 128:
            _cache.popitem(last=False)
    return True


def native_doc_format_error(error):
    """网关是否拒绝了 dict 形态的 file 部件（原生文档格式不兼容）。

    形如 OpenCode 网关的 ``MMGPT3Item.file Input should be a valid string``
    校验错误：网关只接受 string 形态的 file，与 OpenAI 官方
    ``{"type": "file", "file": {"filename", "file_data"}}`` 格式不兼容。
    必须同时命中格式特征，避免把偶发 400 误判为确定性格式错误。
    """
    text = str(error or '')
    if 'MMGPT3Item' in text and 'Input should be a valid string' in text:
        return True
    return ('content.list' in text and 'Input should be a valid string' in text
            and ("'file'" in text or '"file"' in text))


def _file_part_payload(part):
    if not isinstance(part, dict) or part.get('type') != 'file':
        return None
    info = part.get('file')
    return info if isinstance(info, dict) else None


def downgrade_native_doc_to_text(messages):
    """把 dict 形态 file 部件替换为解析文本部件（返回新列表，原列表不动）。

    无可降级部件返回 None。解析失败/超长时转为明确占位或截断文本，
    绝不把 data URL 带入文本。调用方（chat_llm 400 分支）拿到非 None 后
    经 retry_messages 通道重发一次。
    """
    import base64

    from config import DEFAULT_FILE_TEXT_MAX_CHARS
    from factory.file_factory import extract_text_from_bytes

    def needs_downgrade(content):
        return isinstance(content, list) and any(_file_part_payload(p) is not None for p in content)

    if not any(isinstance(m, dict) and needs_downgrade(m.get('content')) for m in (messages or [])):
        return None
    result = copy.deepcopy(messages)
    for message in result:
        content = message.get('content') if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for index, part in enumerate(content):
            info = _file_part_payload(part)
            if info is None:
                continue
            filename = str(info.get('filename') or '文档')
            text = ''
            try:
                data_url = str(info.get('file_data') or '')
                b64 = data_url.split(',', 1)[1] if ',' in data_url else data_url
                text = extract_text_from_bytes(filename, base64.b64decode(b64)) or ''
            except Exception as exc:
                text = ''
                parse_error = str(exc)
            else:
                parse_error = ''
            if text.strip():
                truncated = len(text) > DEFAULT_FILE_TEXT_MAX_CHARS
                body = text[:DEFAULT_FILE_TEXT_MAX_CHARS] if truncated else text
                content[index] = {'type': 'text', 'text': (
                    f'[文档 {filename} 原生格式不受当前网关支持，已自动转为文本'
                    f'（共 {len(text)} 字符' + ('，已截断' if truncated else '') + '）：]\n' + body)}
            else:
                content[index] = {'type': 'text', 'text': (
                    f'[文档 {filename} 原生格式不受当前网关支持，且文本解析失败'
                    f'（{parse_error or "无文本内容"}）：请改用 read_document 文本模式分页读取。]')}
    return result


def downgrade_native_doc_on_format_error(error, messages):
    """网关 file 部件格式错误时返回降级后的 messages（转解析文本），否则 None。

    供 chat_llm 400 分支调用：命中时经 retry_messages 通道重发一次（不计
    网络重试），与 MEDIA_LIMIT_DOWNGRADE 同模式。降级后请求里不再有 dict
    形态 file 部件，不会重复触发，无循环风险。
    """
    if not native_doc_format_error(error):
        return None
    return downgrade_native_doc_to_text(messages)


# ---------- input_audio 双格式兼容（OpenAI 纯 base64 vs DashScope data URL） ----------
# OpenAI 官方要求 input_audio.data 为纯 base64；DashScope compatible-mode
# （qwen-omni / qwen-asr 等，含转发到它的网关如 opencode）要求
# ``data:<mime>;base64,<b64>`` data URL 形态——纯 base64 会被当 URL 校验并报
# 「The provided URL does not appear to be valid」。两条防线：
#   1. 主动：端点 host 是 dashscope.aliyuncs.com 时发送前直接转 data URL
#      （避免一次必败请求）；
#   2. 反应式兜底：任意端点报上述确定性签名且请求里有纯 base64 音频部件时，
#      转 data URL 经 retry_messages 通道重发一次（覆盖未知网关转发场景）。
# 转换后 data 以 data: 开头，两个函数第二次都返回原样/None，无循环风险。
_AUDIO_MIME_BY_FORMAT = {
    'wav': 'audio/wav', 'mp3': 'audio/mpeg', 'm4a': 'audio/mp4',
    'aac': 'audio/aac', 'ogg': 'audio/ogg', 'opus': 'audio/ogg',
    'flac': 'audio/flac', 'amr': 'audio/amr',
}


def _audio_data_url(data: str, fmt) -> str:
    mime = _AUDIO_MIME_BY_FORMAT.get(str(fmt or '').strip().lower(), '')
    # 未知格式用空 mime（DashScope ASR 文档同款 ``data:;base64,`` 写法）
    return f'data:{mime};base64,{data}'


def _pure_base64_audio_part(part):
    """识别可转换的纯 base64 音频部件；http(s)/已内联 data:/media:// 引用不动。"""
    if not isinstance(part, dict) or part.get('type') != 'input_audio':
        return None
    audio = part.get('input_audio')
    if not isinstance(audio, dict):
        return None
    data = audio.get('data')
    if not isinstance(data, str) or not data:
        return None
    lowered = data.lstrip().lower()
    if lowered.startswith(('data:', 'http://', 'https://', 'media://')):
        return None
    return audio


def _convert_audio_parts(messages):
    """把纯 base64 音频部件转为 data URL 形态；无可转换部件返回 None（原列表不动）。"""
    if not any(isinstance(msg, dict) and isinstance(msg.get('content'), list)
               and any(_pure_base64_audio_part(p) is not None for p in msg['content'])
               for msg in (messages or [])):
        return None
    result = copy.deepcopy(messages)
    for msg in result:
        content = msg.get('content') if isinstance(msg, dict) else None
        if not isinstance(content, list):
            continue
        for index, part in enumerate(content):
            audio = _pure_base64_audio_part(part)
            if audio is None:
                continue
            content[index] = {**part, 'input_audio': {
                **audio, 'data': _audio_data_url(audio['data'], audio.get('format'))}}
    return result


def normalize_input_audio_for_endpoint(messages, endpoint_url):
    """DashScope 端点主动转 data URL（其余端点保持 OpenAI 纯 base64 原样）。"""
    try:
        host = (re.sub(r'^https?://', '', str(endpoint_url or ''), flags=re.I)
                .split('/', 1)[0].split(':', 1)[0].lower())
    except Exception:
        return messages
    if not (host == 'dashscope.aliyuncs.com' or host.endswith('.dashscope.aliyuncs.com')):
        return messages
    converted = _convert_audio_parts(messages)
    return converted if converted is not None else messages


def audio_base64_url_error(error) -> bool:
    """供应商把纯 base64 音频当 URL 校验失败的确定性签名（DashScope 系实测）。"""
    text = str(error or '')
    return ('provided URL does not appear to be valid' in text
            or ('URL does not appear to be valid' in text and 'invalid_parameter_error' in text))


def upgrade_audio_on_url_error(error, messages):
    """命中签名且有纯 base64 音频部件时返回 data URL 形态的新 messages，否则 None。

    供 chat_llm 400 分支调用：经 retry_messages 通道重发一次（不计网络重试），
    与 NATIVE_DOC_TEXT_DOWNGRADE 同模式；转换幂等，无循环风险。
    """
    if not audio_base64_url_error(error):
        return None
    return _convert_audio_parts(messages)


_VIDEO_REJECTED_PATTERNS = (
    re.compile(r"video.{0,40}too short", re.I),
    re.compile(r"too short.{0,40}video", re.I),
    re.compile(r"invalid.{0,20}video", re.I),
    re.compile(r"video.{0,20}invalid", re.I),
    re.compile(r"failed to load video", re.I),
    re.compile(r"unsupported.{0,20}video", re.I),
    re.compile(r"video.{0,20}not.{0,20}support", re.I),
    re.compile(r"cannot.{0,20}(load|parse|decode).{0,20}video", re.I),
)

# 降级输入 clip 上限：超过则跳过该部件（原错误透出，避免超大解码内存 spike）
_VIDEO_DOWNGRADE_MAX_BYTES = 200 * 1024 * 1024


def video_rejected_error(error) -> bool:
    """供应商拒收视频的文本签名（400 文案，大小写不敏感）。"""
    text = str(error or "")
    return any(p.search(text) for p in _VIDEO_REJECTED_PATTERNS)


def _video_data_url_bytes(part):
    """video_url 部件内联 data: 视频字节；非内联/非法返回 None。"""
    if not isinstance(part, dict) or part.get("type") != "video_url":
        return None
    value = part.get("video_url")
    url = value.get("url") if isinstance(value, dict) else None
    if not isinstance(url, str) or ";base64," not in url:
        return None
    import base64

    try:
        return base64.b64decode(url.split(";base64,", 1)[1])
    except Exception:
        return None


def _frames_sheet_for_clip_bytes(raw: bytes):
    """clip 字节 → 关键帧拼图部件（均匀 6 帧；失败返回 None）。

    自包含降级：失败片段本身就是抽帧源（即失败区间），无需反查源文件；
    临时文件随调随清，不写会话缓存（降级一次性的，重试命中即复用内存结果）。
    """
    import tempfile
    from pathlib import Path

    from memory import file_memory as fm

    try:
        with tempfile.TemporaryDirectory(prefix="video_downgrade_") as tmp:
            src = Path(tmp) / "clip.mp4"
            src.write_bytes(raw)
            built = fm._build_video_frames_sheet(src, Path(tmp) / "cache", None, None, None, None)
    except Exception:
        return None
    if not isinstance(built, dict) or built.get("error"):
        return None
    part = built.get("part")
    if not isinstance(part, dict) or part.get("type") != "image_url":
        return None
    return part


def downgrade_video_on_error(error, messages):
    """命中视频拒收签名时把内联视频部件换成关键帧拼图，返回新 messages，否则 None。

    供 chat_llm 400/SSE-error 分支调用：经 retry_messages 通道重发一次
    （不计网络重试），与 AUDIO_DATA_URL_UPGRADE 同模式。转换后消息里不再
    有 video_url 部件，天然无循环风险；http 直链与超大片段跳过（无可转换
    部件时返回 None，原错误透出）。
    """
    if not video_rejected_error(error):
        return None
    if not any(
        isinstance(msg, dict)
        and isinstance(msg.get("content"), list)
        and any(_video_data_url_bytes(p) is not None for p in msg["content"])
        for msg in (messages or [])
    ):
        return None
    result = copy.deepcopy(messages)
    converted_any = False
    for msg in result:
        content = msg.get("content") if isinstance(msg, dict) else None
        if not isinstance(content, list):
            continue
        for index, part in enumerate(content):
            raw = _video_data_url_bytes(part)
            if raw is None or len(raw) > _VIDEO_DOWNGRADE_MAX_BYTES:
                continue
            sheet_part = _frames_sheet_for_clip_bytes(raw)
            if sheet_part is None:
                continue
            content[index] = sheet_part
            converted_any = True
    return result if converted_any else None
