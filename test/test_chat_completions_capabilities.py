"""chat-completions 发包边界：reasoning_effort 可选 + parameterCapabilities 过滤。

口径与 messages/responses 协议对齐：
- reasoning_effort 仅显式设置且非空时发送（部分服务检测到该字段直接拒收）；
- 模型 parameterCapabilities 声明为 false 的字段在最终发包边界过滤。
"""
import unittest

from chat.chat_llm import ChatLLM
from chat.protocols import responses as responses_proto
from config import ChatLLMRequest


def _request(**kwargs):
    kwargs.setdefault("messages", [{"role": "user", "content": "hi"}])
    return ChatLLMRequest(**kwargs)


class ChatCompletionsCapabilitiesTests(unittest.TestCase):
    def test_reasoning_effort_unset_not_sent(self):
        request = _request()
        self.assertIsNone(request.reasoning_effort)
        payload = ChatLLM._build_request_payload(request, False, "m")
        self.assertNotIn("reasoning_effort", payload)

    def test_reasoning_effort_explicit_sent(self):
        payload = ChatLLM._build_request_payload(_request(reasoning_effort="high"), False, "m")
        self.assertEqual(payload["reasoning_effort"], "high")

    def test_reasoning_effort_empty_string_not_sent(self):
        payload = ChatLLM._build_request_payload(_request(reasoning_effort=""), False, "m")
        self.assertNotIn("reasoning_effort", payload)

    def test_capabilities_false_strips_explicit_effort(self):
        config = {"selected_model_id": "m", "parameterCapabilities": {"reasoning_effort": False}}
        payload = ChatLLM._build_request_payload(_request(reasoning_effort="high"), False, "m", config=config)
        self.assertNotIn("reasoning_effort", payload)

    def test_capabilities_false_strips_temperature(self):
        config = {"selected_model_id": "m", "parameterCapabilities": {"temperature": False}}
        payload = ChatLLM._build_request_payload(_request(), False, "m", config=config)
        self.assertNotIn("temperature", payload)
        # 未声明的字段不受影响
        self.assertIn("top_p", payload)

    def test_capabilities_absent_keeps_defaults(self):
        payload = ChatLLM._build_request_payload(_request(), False, "m")
        self.assertEqual(payload["temperature"], 0.7)
        self.assertEqual(payload["top_p"], 1.0)

    def test_capabilities_strips_extra_body_injected_key(self):
        # 过滤发生在 extra_body 合并之后：注入的键同样被拦下
        config = {"selected_model_id": "m", "parameterCapabilities": {"reasoning_effort": False}}
        request = _request(extra_body={"reasoning_effort": "max"})
        payload = ChatLLM._build_request_payload(request, False, "m", config=config)
        self.assertNotIn("reasoning_effort", payload)

    def test_capabilities_snake_case_key_supported(self):
        config = {"selected_model_id": "m", "parameter_capabilities": {"reasoning_effort": False}}
        payload = ChatLLM._build_request_payload(_request(reasoning_effort="high"), False, "m", config=config)
        self.assertNotIn("reasoning_effort", payload)


class ResponsesExplicitNoneTests(unittest.TestCase):
    def test_explicit_none_effort_not_leaked(self):
        request = _request(reasoning_effort=None)
        self.assertIn("reasoning_effort", request.model_fields_set)
        result = responses_proto.parameters(request, {"selected_model_id": "m"}, False)
        self.assertNotIn("reasoning", result)


class SubAgentEffortNoneSafeTests(unittest.TestCase):
    def _runner(self):
        from factory.agent_runtime.sub_agent import SubAgentContext, SubAgentRunner, new_agent_id

        async def emit(_payload):
            return None

        ctx = SubAgentContext(
            agent_id=new_agent_id(),
            parent_agent_id="main",
            parent_tool_call_id="call_p1",
            parent_tool_index=0,
            agent_index=0,
            session_id="test-session",
            task="t",
            initial_todo=[],
            tools=[],
            tool_servers={},
            max_rounds=1,
            timeout_seconds=0,
            reply_max_chars=100,
            emit_event=emit,
            stop_checker=lambda: False,
        )
        return SubAgentRunner(ctx)

    def test_unset_effort_stays_none(self):
        request = self._runner()._build_request({})
        self.assertIsNone(request.reasoning_effort)
        self.assertNotIn("reasoning_effort", request.model_fields_set)

    def test_falsy_bucket_value_keeps_none(self):
        request = self._runner()._build_request({"reasoning_effort": ""})
        self.assertIsNone(request.reasoning_effort)
        self.assertNotIn("reasoning_effort", request.model_fields_set)

    def test_explicit_bucket_value_sent(self):
        request = self._runner()._build_request({"reasoning_effort": "low"})
        self.assertEqual(request.reasoning_effort, "low")


if __name__ == "__main__":
    unittest.main()
