# coding: utf-8
"""Responses 预检的媒体感知估算（压缩后误报超窗回归）。

根因：无状态模式每请求发送全量本地上下文，窗口含 MB 级图片 base64
（视频帧拼图）与推理密文；_precheck 用裸 estimate_text_tokens 按字符
估算（8MB base64 ≈ 200 万 token），远超服务商实际计费（43MB 请求实际
仅计 44.6 万）。正常请求因含 reasoning 项被整体跳过而不触发；本轮压缩
把推理项摘要掉之后跳过失效，估算误报超窗、中断任务。
修复：estimate_native_tokens 把结构化媒体/密文字段替换为固定占位后再估算。
"""
# 标准库
from unittest.mock import patch

# 第三方库
import pytest

# 自定义模块
from chat import responses_client as client
from chat.protocols.errors import ResponsesProtocolError
from chat.protocols.responses_content import estimate_native_tokens
from factory.agent_runtime.chat_runtime import (
    MULTIMODAL_PART_PLACEHOLDER_TOKENS, estimate_text_tokens)


def _image_part(size=400000):
    return {"type": "input_image", "image_url": "data:image/jpeg;base64," + "A" * size,
            "detail": "auto"}


def _media_window():
    return [
        {"role": "user", "content": [{"type": "input_text", "text": "请读这个视频"}]},
        {"type": "function_call", "call_id": "c1", "name": "read_media",
         "arguments": '{"reference": "a.mp4"}'},
        {"type": "function_call_output", "call_id": "c1",
         "output": [{"type": "input_text", "text": "已读取媒体内容："},
                    _image_part(), _image_part()]},
    ]


class TestEstimateNativeTokens:
    def test_image_data_url_redacted(self):
        window = _media_window()
        assert estimate_text_tokens(window) > 200000  # 裸估算：80 万字符≈20 万 token
        assert estimate_native_tokens(window) < 20000  # 占位后只剩文本+2×1024

    def test_file_data_url_redacted(self):
        part = {"type": "input_file", "filename": "d.pdf",
                "file_data": "data:application/pdf;base64," + "B" * 100000}
        assert estimate_text_tokens(part) > 20000
        assert estimate_native_tokens(part) < 5000

    def test_cipher_redacted_but_summary_counted(self):
        item = {"type": "reasoning", "id": "r1", "encrypted_content": "C" * 100000,
                "summary": [{"type": "summary_text", "text": "hello"}]}
        assert estimate_text_tokens(item) > 20000
        value = estimate_native_tokens(item)
        assert value < 5000
        assert value >= MULTIMODAL_PART_PLACEHOLDER_TOKENS  # 密文占 1 个占位

    def test_http_url_and_text_kept_verbatim(self):
        part = {"type": "input_image", "image_url": "https://x/y.png", "detail": "auto"}
        assert estimate_native_tokens(part) == estimate_text_tokens(part)
        text = "z" * 8000
        window = [{"role": "user", "content": [{"type": "input_text", "text": text}]}]
        assert estimate_native_tokens(window) == estimate_text_tokens(window)

    def test_arguments_and_plain_output_counted(self):
        call = {"type": "function_call", "call_id": "c", "name": "run",
                "arguments": "q" * 8000}
        assert estimate_native_tokens(call) == estimate_text_tokens(call)
        out = {"type": "function_call_output", "call_id": "c", "output": "w" * 8000}
        assert estimate_native_tokens(out) == estimate_text_tokens(out)

    def test_input_not_mutated_and_weird_shapes_safe(self):
        window = _media_window()
        before = estimate_text_tokens(window)
        estimate_native_tokens(window)
        assert estimate_text_tokens(window) == before  # 原对象不动
        weird = [{"type": {"nested": 1}, "x": [1, {"y": None}]}, "s", 1, None]
        assert estimate_native_tokens(weird) == estimate_text_tokens(weird)


class TestPrecheck:
    def test_media_window_without_reasoning_passes(self):
        """压缩后形态（无 reasoning 项）：媒体不再误报超窗。"""
        payload = {"input": _media_window(), "max_output_tokens": 20000}
        client._precheck(payload, {"session_id": "s"}, {"maxInputTokens": 280000})
        assert payload["max_output_tokens"] == 20000  # 幻影 token 不再挤压输出预算

    def test_window_with_reasoning_still_skipped(self):
        payload = {"input": _media_window() + [
            {"type": "reasoning", "id": "r", "encrypted_content": "C" * 100000}],
            "max_output_tokens": 20000}
        client._precheck(payload, {"session_id": "s"}, {"maxInputTokens": 280000})
        assert payload["max_output_tokens"] == 20000

    def test_huge_plain_text_still_rejected(self):
        """真阳性：2MB 纯文本仍拦截（文本是真实 token）。"""
        payload = {"input": [{"role": "user", "content": [
            {"type": "input_text", "text": "x" * 2000000}]}], "max_output_tokens": 20000}
        with pytest.raises(ResponsesProtocolError):
            client._precheck(payload, {"session_id": "s"}, {"maxInputTokens": 280000})

    def test_no_maximum_is_noop(self):
        payload = {"input": _media_window(), "max_output_tokens": 20000}
        client._precheck(payload, {"session_id": "s"}, {})
        assert payload["max_output_tokens"] == 20000

    def test_output_budget_clamped_on_near_miss(self):
        text = "x" * 1080000  # ≈27 万 token，280k 窗口内但挤压输出
        payload = {"input": [{"role": "user", "content": [
            {"type": "input_text", "text": text}]}], "max_output_tokens": 20000}
        client._precheck(payload, {"session_id": "s"}, {"maxInputTokens": 280000})
        assert 0 < payload["max_output_tokens"] < 20000

    def test_chained_delta_with_media_not_rejected(self):
        head = {"response": {"output": [{"type": "message"}],
                             "usage": {"input_tokens": 100000, "output_tokens": 1000}}}
        payload = {"previous_response_id": "resp_1", "input": _media_window(),
                   "max_output_tokens": 20000}
        state = {"session_id": "s", "head_record_id": "r" * 32}
        with patch.object(client.responses_store, "load_record", return_value=head):
            client._precheck(payload, state, {"maxInputTokens": 280000})
        assert payload["max_output_tokens"] == 20000

    def test_chained_delta_with_huge_text_rejected(self):
        head = {"response": {"output": [{"type": "message"}],
                             "usage": {"input_tokens": 100000, "output_tokens": 1000}}}
        payload = {"previous_response_id": "resp_1",
                   "input": [{"role": "user", "content": [
                       {"type": "input_text", "text": "x" * 2000000}]}],
                   "max_output_tokens": 20000}
        state = {"session_id": "s", "head_record_id": "r" * 32}
        with patch.object(client.responses_store, "load_record", return_value=head):
            with pytest.raises(ResponsesProtocolError):
                client._precheck(payload, state, {"maxInputTokens": 280000})


class TestRemoteCompactionNeeded:
    def _state(self):
        return {"session_id": "s", "scope": "chat_model", "head_record_id": "r" * 32}

    def test_media_pending_not_spurious(self):
        """待发送媒体不应独自触发远端压缩（文本很小）。"""
        from factory.agent_runtime import context_compaction as cc
        head = {"response": {"output": [{"type": "message"}],
                             "usage": {"input_tokens": 100000, "output_tokens": 1000}}}
        request = type("Req", (), {"session_id": "s"})()
        with patch.object(client.responses_store, "load_record", return_value=head), \
             patch.object(client.responses_store, "needs_compaction_activation", return_value=False), \
             patch.object(cc, "load_context_compaction_settings",
                          return_value=type("S", (), {"trigger_ratio": 0.8})()):
            assert client.remote_compaction_needed(
                request, {"maxInputTokens": 280000}, self._state(),
                _media_window()) is False

    def test_huge_text_pending_triggers(self):
        from factory.agent_runtime import context_compaction as cc
        head = {"response": {"output": [{"type": "message"}],
                             "usage": {"input_tokens": 100000, "output_tokens": 1000}}}
        request = type("Req", (), {"session_id": "s"})()
        pending = [{"role": "user", "content": [{"type": "input_text", "text": "x" * 2000000}]}]
        with patch.object(client.responses_store, "load_record", return_value=head), \
             patch.object(client.responses_store, "needs_compaction_activation", return_value=False), \
             patch.object(cc, "load_context_compaction_settings",
                          return_value=type("S", (), {"trigger_ratio": 0.8})()):
            assert client.remote_compaction_needed(
                request, {"maxInputTokens": 280000}, self._state(), pending) is True
