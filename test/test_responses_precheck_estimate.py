# coding: utf-8
"""Responses 预检的媒体感知估算（压缩后误报超窗回归 + 死区误报回归）。

根因 1（媒体）：无状态模式每请求发送全量本地上下文，窗口含 MB 级图片
base64（视频帧拼图）与推理密文；_precheck 用裸 estimate_text_tokens 按
字符估算（8MB base64 ≈ 200 万 token），远超服务商实际计费（43MB 请求实际
仅计 44.6 万）。正常请求因含 reasoning 项被整体跳过而不触发；本轮压缩
把推理项摘要掉之后跳过失效，估算误报超窗、中断任务。
根因 2（死区）：模型切换后全量本地窗口走 json.dumps 整窗序列化估算，
把键名/括号/引号等结构符号也算成 token（270k 量级虚高数千）——纯历史
未达压缩阈值（不压缩）、P1 按 chat 口径放行（状态栏显示 96.5% 未超限），
预检却按 native 口径拦截。修复：estimate_native_tokens 只计值文本与
单条固定开销（与 estimate_message_tokens 同构），不再计 JSON 结构符号；
预检报错携带预估/窗口数字与构成。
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

    def test_http_url_and_text_count_values_only(self):
        from util.token_estimate import text_token_estimate
        part = {"type": "input_image", "image_url": "https://x/y.png", "detail": "auto"}
        # http 短链按文本计（非 data 不占位），不计 JSON 键名/括号
        assert estimate_native_tokens(part) == text_token_estimate("https://x/y.png")
        text = "z" * 8000
        window = [{"role": "user", "content": [{"type": "input_text", "text": text}]}]
        assert estimate_native_tokens(window) == (
            4 + text_token_estimate("user") + text_token_estimate(text))
        assert estimate_native_tokens(window) < estimate_text_tokens(window)  # 结构符号已剔除

    def test_arguments_and_plain_output_counted(self):
        from util.token_estimate import text_token_estimate
        call = {"type": "function_call", "call_id": "c", "name": "run",
                "arguments": "q" * 8000}
        assert estimate_native_tokens(call) == (
            4 + text_token_estimate("c") + text_token_estimate("run")
            + text_token_estimate("q" * 8000))
        out = {"type": "function_call_output", "call_id": "c", "output": "w" * 8000}
        assert estimate_native_tokens(out) == (
            4 + text_token_estimate("c") + text_token_estimate("w" * 8000))

    def test_input_not_mutated_and_weird_shapes_safe(self):
        window = _media_window()
        before = estimate_text_tokens(window)
        estimate_native_tokens(window)
        assert estimate_text_tokens(window) == before  # 原对象不动（只读遍历，无复制改写）
        weird = [{"type": {"nested": 1}, "x": [1, {"y": None}]}, "s", 1, None]
        # 未知结构回退 JSON 口径（宁可高估）；标量按文本计
        assert estimate_native_tokens(weird) == estimate_text_tokens(weird[0]) + 1 + 1
        assert estimate_native_tokens(weird) <= estimate_text_tokens(weird)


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


class TestNativeChatParity:
    """模型切换后全量窗口：native 估算须与展示/压缩的 chat 口径一致。

    死区复现：58 轮工具调用历史，chat 口径 27 万（P1 放行、状态栏显示
    未超限、纯历史未达压缩阈值），旧 native 口径 json.dumps 整窗序列化
    虚高数千而误报超窗。
    """

    def _history(self, rounds=58):
        messages = []
        for i in range(rounds):
            messages.append({"role": "user", "content": "问题%d " % i + "请帮我看看这段代码" * 20})
            messages.append({
                "role": "assistant",
                "content": "我来分析一下" * 30,
                "tool_calls": [{
                    "id": "call_%d" % i,
                    "type": "function",
                    "function": {"name": "read_file",
                                 "arguments": '{"path": "a.py", "note": "%s"}' % ("x" * 200)},
                }],
            })
            messages.append({"role": "tool", "tool_call_id": "call_%d" % i,
                             "content": "文件内容 " * 1000})
        messages.append({"role": "user", "content": "现在命令执行完成输出结果是通过echo特殊字符实现的" * 5})
        return messages

    def test_full_window_parity_within_one_percent(self):
        from chat.protocols.responses_content import convert_messages
        from factory.agent_runtime.chat_runtime import estimate_messages_tokens
        messages = self._history()
        chat_total = estimate_messages_tokens(messages)
        assert 260000 < chat_total < 280000  # 落在死区量级
        native_total = estimate_native_tokens(convert_messages(messages))
        assert abs(native_total - chat_total) / chat_total < 0.01

    def test_dead_zone_payload_passes_precheck(self):
        from chat.protocols.responses_content import convert_messages
        tools = [{"type": "function",
                  "function": {"name": "t%d" % i, "description": "d" * 200,
                               "parameters": {"type": "object"}}} for i in range(30)]
        payload = {"input": convert_messages(self._history()),
                   "instructions": "系统提示 " * 1000,
                   "tools": tools, "max_output_tokens": 20000}
        client._precheck(payload, {"session_id": "s"}, {"maxInputTokens": 280000})  # 不抛错
        assert payload["max_output_tokens"] < 20000  # 余量挤压仍生效

    def test_rejection_carries_numbers(self):
        payload = {"input": [{"role": "user", "content": [
            {"type": "input_text", "text": "x" * 2000000}]}],
            "max_output_tokens": 20000}
        with pytest.raises(ResponsesProtocolError,
                            match=r"500005 tokens.*280000 tokens.*窗口 500005"):
            client._precheck(payload, {"session_id": "s"}, {"maxInputTokens": 280000})

    def test_chained_rejection_carries_remote_breakdown(self):
        head = {"response": {"output": [{"type": "message"}],
                             "usage": {"input_tokens": 279000, "output_tokens": 1000}}}
        payload = {"previous_response_id": "resp_1",
                   "input": [{"role": "user", "content": [
                       {"type": "input_text", "text": "hi"}]}],
                   "max_output_tokens": 20000}
        state = {"session_id": "s", "head_record_id": "r" * 32}
        with patch.object(client.responses_store, "load_record", return_value=head):
            with pytest.raises(ResponsesProtocolError, match=r"远端已用 280000、本次增量"):
                client._precheck(payload, state, {"maxInputTokens": 280000})
