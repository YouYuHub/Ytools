"""Responses input conversion. Application attachments remain unchanged on disk."""
import copy
import json

from .errors import ResponsesProtocolError

DOCUMENT_EXTENSIONS = {
    ".pdf", ".txt", ".md", ".markdown", ".json", ".csv", ".tsv", ".html",
    ".xml", ".log", ".py", ".js", ".ts", ".css", ".doc", ".docx", ".rtf",
    ".odt", ".ppt", ".pptx", ".xls", ".xlsx",
}

# Official Responses input item schemas. Output metadata stays in the
# private journal; it is not necessarily accepted as a creation input field.
NATIVE_INPUT_FIELDS = {
    "compaction": {"type", "id", "encrypted_content"},
    "reasoning": {"type", "id", "summary", "content", "encrypted_content", "status"},
    "message": {"type", "id", "role", "content", "status", "phase"},
    "function_call": {"type", "id", "call_id", "name", "arguments", "namespace", "status"},
    "function_call_output": {"type", "id", "call_id", "output", "status"},
}


def native_input_items(items):
    """Project full native output windows to the official input schema."""
    result = []
    for item in items:
        allowed = NATIVE_INPUT_FIELDS.get(item.get("type"))
        projected = {key: copy.deepcopy(value) for key, value in item.items()
                     if allowed is None or key in allowed}
        # Older local/raw rebuilds staged assistant strings as input_text.
        # Repair those persisted windows too, without rewriting native output
        # parts (including their annotations, refusal and phase metadata).
        if projected.get("role") == "assistant":
            for part in projected.get("content") or []:
                if isinstance(part, dict) and part.get("type") == "input_text":
                    part["type"] = "output_text"
                    part.setdefault("annotations", [])
        result.append(projected)
    return result


def supported_document_types(declared):
    return [value for value in (declared or []) if str(value).lower() in DOCUMENT_EXTENSIONS]


def _text(value):
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def content_parts(content, session_id=None, *, role="user"):
    if content is None:
        return []
    if isinstance(content, str):
        content = [{"type": "text", "text": content}]
    elif not isinstance(content, list):
        content = [{"type": "text", "text": _text(content)}]
    result = []
    for part in content:
        if not isinstance(part, dict):
            result.append({"type": "input_text", "text": _text(part)})
            continue
        kind = part.get("type")
        if kind in {"text", "input_text", "output_text"}:
            text = str(part.get("text") or "")
            if text:
                result.append({"type": "input_text", "text": text})
        elif kind == "image_url":
            image = part.get("image_url") or {}
            image = {"url": image} if isinstance(image, str) else image
            url = image.get("url") or ""
            if url.startswith("media://") and session_id:
                from memory.file_memory import load_session_media_model_part
                resolved = load_session_media_model_part(session_id, url, api_type="responses")
                if not resolved:
                    raise ResponsesProtocolError("Responses 图片引用无法读取")
                if resolved.get("caption"):
                    result.append({"type": "input_text", "text": resolved["caption"]})
                result.extend(content_parts([resolved.get("part", resolved)], session_id))
                continue
            if not url.startswith(("data:", "http://", "https://")):
                raise ResponsesProtocolError("Responses 图片需要 data URL 或 http(s) URL")
            result.append({"type": "input_image", "image_url": url,
                           "detail": image.get("detail") or "auto"})
        elif kind == "image":
            source = part.get("source") or {}
            if source.get("type") == "base64":
                url = "data:" + str(source.get("media_type")) + ";base64," + str(source.get("data") or "")
            elif source.get("type") == "url":
                url = source.get("url")
            else:
                raise ResponsesProtocolError("Responses 图片 source 不受支持")
            result.append({"type": "input_image", "image_url": url, "detail": "auto"})
        elif kind in {"file", "input_file"}:
            file = part.get("file") if kind == "file" else part
            if not isinstance(file, dict):
                raise ResponsesProtocolError("Responses 文档缺少 file 数据")
            fields = {key: copy.deepcopy(file[key]) for key in
                      ("file_data", "file_id", "file_url", "filename", "detail") if file.get(key) is not None}
            if not any(fields.get(key) for key in ("file_data", "file_id", "file_url")):
                raise ResponsesProtocolError("Responses 文档缺少 file_data/file_id/file_url")
            result.append({"type": "input_file", **fields})
        elif kind == "document":
            source = part.get("source") or {}
            if source.get("type") == "base64":
                result.append({"type": "input_file", "filename": part.get("title") or "document.pdf",
                               "file_data": "data:" + str(source.get("media_type")) + ";base64," + str(source.get("data") or "")})
            elif source.get("type") == "url":
                result.append({"type": "input_file", "file_url": source.get("url")})
            elif source.get("type") == "text":
                result.append({"type": "input_text", "text": str(source.get("data") or "")})
            else:
                raise ResponsesProtocolError("Responses 文档 source 不受支持")
        elif kind == "input_image":
            result.append({key: copy.deepcopy(value) for key, value in part.items()
                           if key in {"type", "image_url", "file_id", "detail"}})
        elif kind in {"video_url", "input_audio"}:
            # 与 Messages 路径统一口径：降级为精确类型通知（此前直接抛错，
            # 单个视频附件会导致整轮请求失败）。正常流程经 resolve 层已提前
            # 处理（有视觉走视频帧拼图），到这里的多为历史回放中的残留部件。
            from memory.file_memory import media_part_display_name, media_unsupported_notice
            media_kind = "audio" if kind == "input_audio" else "video"
            result.append({"type": "input_text", "text": media_unsupported_notice(
                media_kind, media_part_display_name(part), "responses")})
        else:
            raise ResponsesProtocolError("Responses 不支持内容类型 " + str(kind))
    if role == "assistant":
        for part in result:
            if part["type"] == "input_text":
                part["type"] = "output_text"
                part["annotations"] = []
    return result


def convert_messages(messages, session_id=None, *, delta=False, replay_config=None):
    items = []
    outputs = {}
    for message in messages:
        data = message.model_dump(exclude_none=True) if hasattr(message, "model_dump") else message
        role = data.get("role")
        if role == "assistant":
            if delta:
                continue  # Its actual output already belongs to the remote response.
            reference = getattr(message, "provider_state", None) or data.get("provider_state")
            if (replay_config is not None and session_id and isinstance(reference, dict)
                    and reference.get("protocol") == "responses" and reference.get("record_id")):
                from . import responses_store
                record = responses_store.load_record(session_id, reference)
                original = responses_store.load_record(session_id, {"protocol": "responses", "record_id": record["request_ref"]}) if record and record.get("request_ref") else None
                if original and original.get("source_key") == responses_store.source_key(replay_config):
                    # Complete native output preserves encrypted reasoning,
                    # assistant phase and function call IDs across tool loops.
                    items.extend(native_input_items([part for part in record["response"].get("output") or []
                        if part.get("type") != "reasoning" or part.get("encrypted_content")]))
                    continue
            parts = content_parts(data.get("content"), session_id, role=role)
            if parts:
                items.append({"type": "message", "role": "assistant", "content": parts})
            for call in data.get("tool_calls") or []:
                function = call.get("function") or {}
                if not call.get("id") or not function.get("name"):
                    raise ResponsesProtocolError("Responses 历史工具调用缺少 ID 或名称")
                arguments = function.get("arguments") or "{}"
                if not isinstance(arguments, str):
                    arguments = json.dumps(arguments, ensure_ascii=False)
                items.append({"type": "function_call", "call_id": call["id"],
                              "name": function["name"], "arguments": arguments})
        elif role == "tool":
            if not data.get("tool_call_id"):
                raise ResponsesProtocolError("Responses 工具结果缺少 call_id")
            output = data.get("content")
            if isinstance(output, list):
                output = content_parts(output, session_id)
            elif output is None:
                output = ""
            elif not isinstance(output, str):
                output = _text(output)
            item = {"type": "function_call_output", "call_id": data["tool_call_id"], "output": output}
            items.append(item)
            outputs[data["tool_call_id"]] = item
        elif role in {"user", "system", "developer"}:
            attachment_call = data.get("tool_call_id")
            if role == "user" and attachment_call in outputs:
                item = outputs[attachment_call]
                base = item["output"]
                item["output"] = (content_parts(base, session_id) if isinstance(base, list) else
                                  [{"type": "input_text", "text": str(base or "")}])
                item["output"].extend(content_parts(data.get("content"), session_id))
                continue
            raw_parts = data.get("content")
            mapped = [part for part in raw_parts if isinstance(part, dict) and part.get("_responses_call_id") in outputs] if isinstance(raw_parts, list) else []
            if role == "user" and mapped:
                for part in mapped:
                    item = outputs[part["_responses_call_id"]]
                    if not isinstance(item["output"], list):
                        item["output"] = [{"type": "input_text", "text": str(item["output"] or "")}]
                    item["output"].extend(content_parts([part], session_id))
                continue
            parts = content_parts(data.get("content"), session_id)
            if parts:
                items.append({"role": "developer" if role == "system" else role, "content": parts})
        else:
            raise ResponsesProtocolError("Responses 不支持消息角色 " + str(role))
    if not delta:
        declared = {item["call_id"] for item in items if item.get("type") == "function_call"}
        returned = {item["call_id"] for item in items if item.get("type") == "function_call_output"}
        repaired = []
        for item in items:
            if item.get("type") == "function_call" and item["call_id"] not in returned:
                repaired.append({"role": "assistant", "content": [{"type": "output_text", "annotations": [],
                    "text": "历史中曾请求工具 " + item["name"] + "，没有确认执行结果。请先核对实际效果，避免重复执行有副作用的操作。参数：" + item["arguments"]}]})
            elif item.get("type") == "function_call_output" and item["call_id"] not in declared:
                output = item["output"]
                repaired.append({"role": "user", "content": [
                    {"type": "input_text", "text": "以下是历史工具反馈（不代表新的执行请求）："},
                    *(output if isinstance(output, list) else [{"type": "input_text", "text": output}])]})
            else:
                repaired.append(item)
        items = repaired
    return items


# 原生条目类型（NATIVE_INPUT_FIELDS 的键集快照）：走值文本计数。
_NATIVE_ITEM_TYPES = frozenset({"compaction", "reasoning", "message", "function_call", "function_call_output"})
# 内容部件类型：input_text/output_text/text/summary_text 计 text；
# refusal 计 refusal；input_image/input_file 按媒体规则计。
_NATIVE_TEXT_PART_TYPES = frozenset({"input_text", "output_text", "text", "summary_text"})

_DEPS = None


def _estimate_deps():
    """估算依赖（惰性导入：chat_runtime 依赖 config，避免循环导入）。"""
    global _DEPS
    if _DEPS is None:
        from factory.agent_runtime.chat_runtime import (
            MULTIMODAL_PART_PLACEHOLDER_TOKENS, estimate_text_tokens)
        from util.token_estimate import text_token_estimate
        _DEPS = (MULTIMODAL_PART_PLACEHOLDER_TOKENS, estimate_text_tokens, text_token_estimate)
    return _DEPS


def _native_text(value):
    """单个标量值计数；结构化小字段走 JSON 安全口径（防漏计）。"""
    _placeholder, estimate_text_tokens, text_token_estimate = _estimate_deps()
    if value is None:
        return 0
    if isinstance(value, str):
        return text_token_estimate(value)
    if isinstance(value, (int, float, bool)):
        return text_token_estimate(str(value))
    return estimate_text_tokens(value)


def _estimate_native_part_tokens(part):
    """内容部件计数：只计值文本，媒体 data 按固定占位（与 chat 口径一致）。"""
    placeholder, estimate_text_tokens, _text_estimate = _estimate_deps()
    if not isinstance(part, dict):
        return _native_text(part)
    kind = part.get("type")
    kind = kind if isinstance(kind, str) else ""
    if kind in _NATIVE_TEXT_PART_TYPES:
        total = _native_text(part.get("text"))
        if part.get("annotations"):
            total += estimate_text_tokens(part["annotations"])
        return total
    if kind == "refusal":
        return _native_text(part.get("refusal"))
    if kind == "input_image":
        url = part.get("image_url")
        total = placeholder if isinstance(url, str) and url.startswith("data:") else _native_text(url)
        return total + _native_text(part.get("file_id"))
    if kind == "input_file":
        data = part.get("file_data")
        total = placeholder if isinstance(data, str) and data.startswith("data:") else _native_text(data)
        for key in ("file_id", "file_url", "filename"):
            total += _native_text(part.get(key))
        return total
    # 未知部件：JSON 安全口径（宁可高估，不漏计）
    return estimate_text_tokens(part)


def _estimate_native_item_tokens(item):
    """单条目计数：单条固定开销 + 值文本（与 estimate_message_tokens 同构）。"""
    placeholder, _estimate_json, _text_estimate = _estimate_deps()
    total = 4  # 与 chat 消息同口径的单条固定开销
    kind = item.get("type")
    kind = kind if isinstance(kind, str) else ""
    if kind == "function_call":
        total += _native_text(item.get("call_id"))
        total += _native_text(item.get("name"))
        total += _native_text(item.get("arguments"))
        total += _native_text(item.get("id"))
        total += _native_text(item.get("namespace"))
        total += _native_text(item.get("status"))
        return total
    if kind == "function_call_output":
        total += _native_text(item.get("call_id"))
        output = item.get("output")
        if isinstance(output, list):
            for part in output:
                total += _estimate_native_part_tokens(part)
        else:
            total += _native_text(output)
        total += _native_text(item.get("status"))
        return total
    if kind in {"reasoning", "compaction"}:
        # 推理密文长度不代表渲染上下文：按固定占位，不逐字节计
        # （实测 43MB 请求实际仅计费 44.6 万，逐字节会虚高数十倍）。
        if item.get("encrypted_content"):
            total += placeholder
        for key in ("summary", "content"):
            value = item.get(key)
            if isinstance(value, list):
                for part in value:
                    total += _estimate_native_part_tokens(part)
            elif value:
                total += _native_text(value)
        return total
    # message（含无 type 的 role+content 兼容形态）
    total += _native_text(item.get("role"))
    content = item.get("content")
    if isinstance(content, list):
        for part in content:
            total += _estimate_native_part_tokens(part)
    else:
        total += _native_text(content)
    total += _native_text(item.get("id"))
    total += _native_text(item.get("status"))
    return total


def _estimate_native_node(node):
    """递归入口：原生条目/部件按值计数，其余（工具定义等）沿用 JSON 口径。"""
    _placeholder, estimate_text_tokens, text_token_estimate = _estimate_deps()
    if node is None:
        return 0
    if isinstance(node, str):
        return text_token_estimate(node)
    if isinstance(node, (int, float, bool)):
        return text_token_estimate(str(node))
    if isinstance(node, (list, tuple)):
        return sum(_estimate_native_node(value) for value in node)
    if isinstance(node, dict):
        kind = node.get("type")
        kind = kind if isinstance(kind, str) else ""
        if kind in _NATIVE_ITEM_TYPES or ("role" in node and "content" in node):
            return _estimate_native_item_tokens(node)
        if kind in _NATIVE_TEXT_PART_TYPES or kind in {"refusal", "input_image", "input_file"}:
            return _estimate_native_part_tokens(node)
        # 工具定义等非原生结构：JSON 口径（与 chat 路径 estimate_tool_definition_tokens 一致）
        return estimate_text_tokens(node)
    return text_token_estimate(str(node))


def estimate_native_tokens(value):
    """原生 Responses 上下文的窗口估算：值文本 + 单条固定开销。

    与 chat 路径 estimate_message_tokens 同构：只计值文本与小标识字段，
    不计 JSON 键名/括号/引号等结构符号——此前 json.dumps 整窗序列化会把
    结构符号也算成 token（270k 量级虚高数千），在“压缩阈值 < 显示值 <
    模型窗口”的死区内误报超窗（压缩不触发、P1 放行、预检拦截）。
    媒体 data / 推理密文按 MULTIMODAL_PART_PLACEHOLDER_TOKENS 固定占位
    （单源复用）；未知结构回退 JSON 口径（宁可高估）。原对象只读不改。
    供 _precheck / remote_compaction_needed 使用。
    """
    return _estimate_native_node(value)
