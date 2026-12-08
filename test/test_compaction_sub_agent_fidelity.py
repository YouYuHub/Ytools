"""压缩摘要的子智能体标识保真：prompt 必须要求原样保留脚注行。"""
import pytest

from factory.agent_runtime.context_compaction import _summary_prompt_text


def _prompt(**kwargs):
    args = {"scope": "单轮工具执行上下文", "output_tokens": 1000,
            "source_tokens_hint": 5000, "concise": False}
    args.update(kwargs)
    return _summary_prompt_text(**args)


def test_base_prompt_requires_verbatim_id_lines():
    text = _prompt()
    assert "[sub_agent_id=agent_xxx" in text
    assert "原样保留" in text
    assert "sub_agent(agent_id=" in text


@pytest.mark.parametrize("scope", ["单轮工具执行上下文", "跨轮会话历史", "累计历史摘要"])
@pytest.mark.parametrize("concise", [True, False])
def test_fidelity_in_all_scopes_and_modes(scope, concise):
    text = _prompt(scope=scope, concise=concise)
    assert "sub_agent_id" in text and "原样保留" in text


def test_concise_mode_carves_out_exception():
    text = _prompt(concise=True)
    assert "不属于可省略的过程叙述" in text


def test_merge_prompts_inherit_id_lines():
    cumulative = _prompt(scope="累计历史摘要")
    assert "子智能体标识行" in cumulative
    segments = _prompt(_summarize_segments=True)
    assert "子智能体标识行" in segments
