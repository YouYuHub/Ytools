"""系统提示词构建模块（factory/system_prompt.py）的单元测试。

覆盖：
- build_runtime_system_text：工作路径行 + 系统提示正文拼接；
- MCP 工具执行超时的可变配置说明：正数秒数分支与 0（不限制）分支；
- 回传长度条件提示（tool_result / reasoning 截断时才出现）；
- chat_factory 的 re-export 兼容（既有导入路径不变）。
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from env_manager import init_path, set_env_vars


def setup_module(module):
    # Import-time init would leak the real repo config into every module
    # collected afterwards; initialise at run time and restore on teardown.
    import copy

    import env_manager

    global _ENV_SNAPSHOT
    _ENV_SNAPSHOT = {
        name: copy.deepcopy(getattr(env_manager, name, None))
        for name in ("env_file", "env_vars", "setting_file", "models_config",
                     "mcp_config", "model_selection", "setting_vars")
    }
    init_path(".")


def teardown_module(module):
    import env_manager

    for name, value in _ENV_SNAPSHOT.items():
        setattr(env_manager, name, value)

from config import DEFAULT_MCP_TOOL_CALL_TIMEOUT_SECONDS  # noqa: E402
from factory import chat_factory as cf  # noqa: E402
from factory import system_prompt as sp  # noqa: E402


def _clear_tool_timeout_env():
    # 把测试写进 .env 的超时清掉（set_env_vars 写 0 即"不限制"，也是合法值；
    # 测试结束统一恢复默认值，避免污染其它用例）
    set_env_vars({"MCP_TOOL_CALL_TIMEOUT_SECONDS": DEFAULT_MCP_TOOL_CALL_TIMEOUT_SECONDS})


class RuntimeSystemTextTests(unittest.TestCase):
    """build_runtime_system_text 的结构。"""

    def test_contains_work_dir_and_prompt(self):
        text = sp.build_runtime_system_text("C:/tmp/demo")
        self.assertIn("当前工作路径为<C:/tmp/demo>", text)
        self.assertIn("当前系统已安装基础 py 环境", text)
        self.assertIn("## 媒体展示（伪标签）", text)

    def test_chat_factory_reexports_runtime_text_builder(self):
        # routers/chat_router 等仍从 chat_factory 导入，re-export 必须同源
        self.assertIs(cf.build_runtime_system_text, sp.build_runtime_system_text)

    def test_text_changes_with_work_dir(self):
        a = sp.build_runtime_system_text("C:/tmp/a")
        b = sp.build_runtime_system_text("C:/tmp/b")
        self.assertIn("<C:/tmp/a>", a)
        self.assertIn("<C:/tmp/b>", b)


class SubAgentSystemTextTests(unittest.TestCase):
    """子智能体系统提示复用运行规则，同时使用独立角色约束。"""

    def test_sub_agent_prompt_has_role_rules_and_omits_parent_media_state(self):
        prompt = sp.build_sub_agent_system_text("C:/tmp/sub-agent")

        self.assertIn("当前工作路径为<C:/tmp/sub-agent>", prompt)
        self.assertIn("你是一个子智能体", prompt)
        self.assertIn("只能调用当前请求 tools 字段中列出的工具", prompt)
        self.assertIn("父智能体可直接引用的结论报告", prompt)
        self.assertNotIn("## 媒体展示（伪标签）", prompt)
        self.assertNotIn("当前模型不支持视觉", prompt)
        self.assertNotIn("read_media", prompt)
        self.assertNotIn("重要内容需要实时告诉用户", prompt)
        # 子智能体禁发富媒体（含 chart）：受众是父模型不是界面
        self.assertIn("Chart", prompt)
        self.assertNotIn("```chart", prompt)


class ChartBlockPromptTests(unittest.TestCase):
    """数据图表提示词：触发条件 + schema + 规则 + 极小示例。"""

    def test_media_prompt_contains_chart_section(self):
        prompt = sp.build_media_tag_prompt()
        self.assertIn("## 数据图表（```chart 代码块）", prompt)
        self.assertIn("bar（柱状/直方图", prompt)
        self.assertIn("hbar（横条", prompt)
        self.assertIn("line（折线", prompt)
        self.assertIn("pie（饼图", prompt)
        self.assertIn('"type": "bar"', prompt)
        self.assertIn("合法 JSON", prompt)

    def test_chart_prompt_included_in_main_but_not_sub_agent(self):
        self.assertIn("```chart", sp.build_sys_prompt())
        self.assertNotIn(
            "## 数据图表", sp.build_sys_prompt(include_media_prompt=False)
        )


class MediaFenceProtocolTests(unittest.TestCase):
    """围栏代码块公共协议：svg/mermaid/canvas/chart 的共用规则只说一遍。"""

    def test_common_protocol_present_and_per_section_boilerplate_removed(self):
        prompt = sp.build_media_tag_prompt()
        self.assertIn("## 代码块通用协议（svg/mermaid/canvas/chart 共用）", prompt)
        self.assertIn("前后留空行", prompt)
        # 各节不再重复通用规则（小写标签/独立成段/未闭合处理只在协议节出现）
        self.assertNotIn("语言标签必须是小写 svg", prompt)
        self.assertNotIn("语言标签必须是小写 mermaid", prompt)
        self.assertNotIn("多张图片用多个 ```svg 代码块", prompt)
        self.assertNotIn("多张图用多个 ```mermaid 代码块", prompt)
        self.assertNotIn("多张图用多个 ```chart 代码块", prompt)
        # 各节特有规则保留
        self.assertIn("viewBox 与 width/height", prompt)
        self.assertIn("flowchart LR", prompt)
        self.assertIn("类目建议", prompt)
        self.assertIn("不要嵌套 ``` 栅栏", prompt)


class ToolCallTimeoutNoteTests(unittest.TestCase):
    """MCP 工具超时的可变配置说明。"""

    @classmethod
    def tearDownClass(cls):
        _clear_tool_timeout_env()

    def _prompt(self, timeout_seconds):
        set_env_vars({"MCP_TOOL_CALL_TIMEOUT_SECONDS": timeout_seconds})
        return sp.build_sys_prompt()

    def test_positive_timeout_mentioned_in_prompt(self):
        prompt = self._prompt(120)
        self.assertIn("MCP 工具单次执行超时为 120 秒", prompt)
        # 当前措辞：说明超时后果与拆分建议（用户改配置后下一轮生效）
        self.assertIn("超时会被中止并返回错误", prompt)
        self.assertIn("拆分", prompt)
        self.assertIn("工具自带的超时参数可设为与配置值相同", prompt)

    def test_zero_timeout_unlimited_branch(self):
        prompt = self._prompt(0)
        self.assertIn("MCP 工具执行不限制超时", prompt)
        self.assertNotIn("单次执行超时为", prompt)

    def test_fractional_timeout_formatting(self):
        prompt = self._prompt(7.5)
        self.assertIn("MCP 工具单次执行超时为 7.5 秒", prompt)

    def test_timeout_note_is_numbered(self):
        # 超时说明应作为编号注意事项出现（模型可按序读取）；
        # 序号不写死：notes 列表新增条目时序号会后移，只断言"N、MCP 工具单次执行超时"形态
        prompt = self._prompt(120)
        self.assertRegex(prompt, r"\d+、MCP 工具单次执行超时为 120 秒")


class ConditionalNoteTests(unittest.TestCase):
    """回传长度类条件提示。"""

    def test_media_prompt_rules(self):
        prompt = sp.build_media_tag_prompt()
        self.assertIn("<image", prompt)
        self.assertIn("media://", prompt)
        self.assertIn("src 使用双引号", prompt)

    def test_sys_prompt_base_lines(self):
        prompt = sp.build_sys_prompt()
        self.assertIn("工具返回 [] 表示空值而不是失败", prompt)
        self.assertIn("重要内容需要实时告诉用户", prompt)
        # 机制分句只在回传长度注记里精确说明，行为句不复述模糊版
        self.assertNotIn("你的思考过程只保留最近一次", prompt)
        self.assertIn("只有最近一次的思考会保留", prompt)

    def test_reasoning_history_stripping_always_mentioned(self):
        # 历史思考剥离是无条件机制：默认全量(-1)与截断(正数)配置下都要说明
        from config import DEFAULT_REASONING_RETURN_MAX_LENGTH
        try:
            set_env_vars({"REASONING_RETURN_MAX_LENGTH": -1})
            prompt = sp.build_sys_prompt()
            self.assertIn("历史轮次的思考过程不会回传给你，只有最近一次的思考会保留", prompt)
            self.assertIn("不要只留在思考里", prompt)
            set_env_vars({"REASONING_RETURN_MAX_LENGTH": 500})
            prompt = sp.build_sys_prompt()
            self.assertIn("历史轮次的思考过程不会回传给你，只有最近一次的思考会保留", prompt)
            self.assertIn("只保留最后 500 字符", prompt)
        finally:
            set_env_vars({"REASONING_RETURN_MAX_LENGTH": DEFAULT_REASONING_RETURN_MAX_LENGTH})

    def test_tool_result_note_points_to_reply_not_summary(self):
        # 工具结果截断注：不承诺"摘要保留"（压缩前截掉即丢失），指引写正文/落盘
        from config import DEFAULT_TOOL_RESULT_RETURN_MAX_LENGTH
        try:
            set_env_vars({"HISTORY_TOOL_RESULT_RETURN_MAX_LENGTH": 800})
            prompt = sp.build_sys_prompt()
            self.assertIn("只回传最前面 800 字符", prompt)
            self.assertIn("不要只留在工具结果里", prompt)
            self.assertNotIn("由上下文摘要保留", prompt)
            set_env_vars({"HISTORY_TOOL_RESULT_RETURN_MAX_LENGTH": 0})
            prompt = sp.build_sys_prompt()
            self.assertIn("只保留工具调用参数", prompt)
            self.assertIn("重要结论应写入正文回复或调用工具落盘", prompt)
        finally:
            set_env_vars({"HISTORY_TOOL_RESULT_RETURN_MAX_LENGTH": DEFAULT_TOOL_RESULT_RETURN_MAX_LENGTH})

    def test_file_tool_selection_priority_is_present(self):
        prompt = sp.build_sys_prompt()
        # 工具路由表：只保留跨工具分工（职责边界是 schema 给不了的）
        self.assertIn("search_files 只搜文件内容、不列文件名", prompt)
        self.assertIn("按文件名查找使用 list_files（若本轮可用）", prompt)
        self.assertIn("读文件用 read_file、局部修改用 edit_file、多文件修改用 apply_patch", prompt)
        self.assertIn("终端任务用 run_command 发起、poll_command 续取输出、stop_command 停止", prompt)
        self.assertIn("输出出现替换字符或乱码时，用 encoding 指定编码重读", prompt)
        # 参数机制以各工具 schema 为准，路由表不得复述（防双源头分叉）
        self.assertNotIn("write_file 的 mode 必传", prompt)
        self.assertNotIn("默认短等", prompt)
        self.assertNotIn("转批处理双写", prompt)
        self.assertNotIn("先软中断再杀树", prompt)
        self.assertNotIn("单独调用 ask_user", prompt)


class ReadMediaNoteTests(unittest.TestCase):
    """read_media 使用指引的条件注入：提示词提及的工具必须与请求 tools 一致。

    核心回归：用户未选择（或后端未注入）read_media 时，系统提示词不得
    提及该工具——"如果可用"式模糊措辞会诱导模型凭空编造工具调用。
    """

    def _sys_prompt(self, *, vision: bool, note: bool) -> str:
        # 显式钉住视觉判定，避免受本机 .env 会话模型配置影响
        original = sp._load_chat_vision_enabled
        sp._load_chat_vision_enabled = lambda: vision
        try:
            return sp.build_sys_prompt(include_read_media_note=note)
        finally:
            sp._load_chat_vision_enabled = original

    def test_note_present_when_tool_injected(self):
        prompt = self._sys_prompt(vision=True, note=True)
        self.assertIn("用 read_media 传入对应 media:// 引用", prompt)

    def test_note_absent_by_default(self):
        # 默认 False：调用方未确认注入时绝不提及（本 bug 的核心回归点）
        prompt = self._sys_prompt(vision=True, note=False)
        self.assertNotIn("read_media", prompt)

    def test_note_absent_without_vision_even_if_selected(self):
        # 视觉能力分叉优先于勾选：不支持视觉的模型永远看不到该指引
        prompt = self._sys_prompt(vision=False, note=True)
        self.assertNotIn("read_media", prompt)
        self.assertIn("不支持视觉", prompt)

    def test_runtime_text_propagates_flag(self):
        original = sp._load_chat_vision_enabled
        sp._load_chat_vision_enabled = lambda: True
        try:
            with_note = sp.build_runtime_system_text("C:/tmp/demo", include_read_media_note=True)
            without_note = sp.build_runtime_system_text("C:/tmp/demo")
        finally:
            sp._load_chat_vision_enabled = original
        self.assertIn("用 read_media 传入对应 media:// 引用", with_note)
        self.assertNotIn("read_media", without_note)


if __name__ == "__main__":
    unittest.main()
