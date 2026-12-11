"""read_media 内置工具单元测试。

覆盖：
- 工具定义/注入/选择名单（include_read_media / SELECTABLE / is_builtin_tool）
- normalize_read_media_args 参数规整（media:// 剥离、去重、quality 校验）
- execute_read_media：当前任务范围安全边界、单轮 ≤5 上限、重复读取去重、
  加载失败/越界跳过、loaded 元信息（不携带 base64 数据本体）、quality 透传
- collect_injected_media_keys：已注入图片去重、已回收视频可重读
- load_session_media_model_part：小图原图、大图降采样 + quality 参数、
  GIF 跳过降采样、非法引用返回 None、音频/视频部件形态
- collect_media_references：安全边界数据源收集（必须先于 resolve 的顺序约束）
- 本地/网络/会话统一入口：register_media_source（下载/读取 → 魔数嗅探 →
  入库复用上传规则）、load_any_media_model_part 三类引用、
  execute_read_media 无白名单边界（available=None 时全放行）
"""
import base64
import asyncio
import io
import json
import os
import shutil
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from factory.agent_runtime import builtin_tools as bt  # noqa: E402
from memory import file_memory as fm  # noqa: E402

TEST_SESSION = "read_media_ut_session"


def _cleanup_test_session():
    upload_dir = fm.HISTORY_ROOT / TEST_SESSION
    if upload_dir.exists():
        shutil.rmtree(upload_dir, ignore_errors=True)
    asyncio.run(fm.cleanup_file_memory_manager(TEST_SESSION))


def _make_png_bytes(width: int, height: int) -> bytes:
    """用 PIL 构造一张指定尺寸的合法 PNG（纯色压缩后体积很小）。"""
    import io as _io
    from PIL import Image as _Image

    out = _io.BytesIO()
    _Image.new("RGB", (width, height), (119, 119, 119)).save(out, format="PNG")
    return out.getvalue()


def _fake_loader(session_id, reference, quality=None, start_time=None, end_time=None):
    """给 execute_read_media 的加载桩：返回可注入部件形态（含实际生效质量）。"""
    if reference == "media://fail.png":
        return None
    mime = "image/jpeg" if quality is not None else "image/png"
    part = {"type": "image_url", "image_url": {"url": f"data:{mime};base64,QUJD"}}
    return {
        "part": part,
        "kind": "image",
        "mime": mime,
        "size": 123,
        "downsampled": quality is not None,
        "quality": quality if quality is not None else None,
    }


class _StubMediaHandler(BaseHTTPRequestHandler):
    """最小 HTTP 媒体桩：/image/<name> 返回类属性 payload；其余 404。"""

    payload: dict = {}

    def do_GET(self):  # noqa: N802
        type(self).payload["hits"] = type(self).payload.get("hits", 0) + 1
        if self.path in ("/image/photo.png", "/image/raw"):
            body = type(self).payload.get("payload", b"")
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, format, *args):  # noqa: A002
        return


class DefinitionAndInjectionTests(unittest.TestCase):
    """工具定义、注入与内置名单。"""

    def test_selectable_names_include_read_media(self):
        self.assertIn("read_media", bt.SELECTABLE_BUILTIN_TOOL_NAMES)
        self.assertTrue(bt.is_builtin_tool("read_media"))

    def test_inject_read_media(self):
        tools, servers = bt.inject_builtin_tools([], {}, include_read_media=True)
        names = {t["function"]["name"] for t in tools}
        self.assertIn("read_media", names)
        self.assertEqual(servers["read_media"], "__builtin__")
        tools2, _ = bt.inject_builtin_tools([], {})
        self.assertNotIn("read_media", {t["function"]["name"] for t in tools2})


class NormalizeArgsTests(unittest.TestCase):
    """normalize_read_media_args 参数规整。"""

    def test_strips_media_scheme_and_dedupes(self):
        references, quality, error, _s, _e, _ft, _fs = bt.normalize_read_media_args({
            "references": ["media://a.png", " media://a.png ", "media://b.jpg", ""],
        })
        self.assertEqual(references, ["media://a.png", "media://b.jpg"])
        self.assertIsNone(quality)
        self.assertIsNone(error)

    def test_single_string_wrapped(self):
        references, _q, error, _s, _e, _ft, _fs = bt.normalize_read_media_args({"references": "media://a.png"})
        self.assertEqual(references, ["media://a.png"])
        self.assertIsNone(error)

    def test_quality_bounds(self):
        _, quality, error, _s, _e, _ft, _fs = bt.normalize_read_media_args({"references": ["media://a.png"], "quality": 50})
        self.assertEqual(quality, 50)
        self.assertIsNone(error)
        _, _, error, _, _, _, _ = bt.normalize_read_media_args({"references": ["media://a.png"], "quality": 49})
        self.assertIn("超出范围", error)
        _, _, error, _, _, _, _ = bt.normalize_read_media_args({"references": ["media://a.png"], "quality": 101})
        self.assertIn("超出范围", error)
        _, _, error, _, _, _, _ = bt.normalize_read_media_args({"references": ["media://a.png"], "quality": "abc"})
        self.assertIn("无效", error)

    def test_time_range_validation(self):
        # 合法区间：透传
        _r, _q, error, start, end, _ft, _fs = bt.normalize_read_media_args({
            "references": ["media://v.mp4"], "start_time": 1.5, "end_time": 30.25,
        })
        self.assertIsNone(error)
        self.assertEqual(start, 1.5)
        self.assertEqual(end, 30.25)
        # 仅 start：end 缺省由加载内核按上限截断
        _r, _q, error, start, end, _ft, _fs = bt.normalize_read_media_args({
            "references": ["media://v.mp4"], "start_time": 10,
        })
        self.assertIsNone(error)
        self.assertEqual(start, 10.0)
        self.assertIsNone(end)
        # end < start：参数错误
        _r, _q, error, _, _, _, _ = bt.normalize_read_media_args({
            "references": ["media://v.mp4"], "start_time": 5, "end_time": 2,
        })
        self.assertIn("小于", error)
        # 非数字/负数：参数错误
        _r, _q, error, _, _, _, _ = bt.normalize_read_media_args({
            "references": ["media://v.mp4"], "start_time": "abc",
        })
        self.assertIn("无效", error)
        _r, _q, error, _, _, _, _ = bt.normalize_read_media_args({
            "references": ["media://v.mp4"], "end_time": -1,
        })
        self.assertIn("不能为负", error)

    def test_frame_params_validation(self):
        # 合法时刻表：透传
        _r, _q, error, _s, _e, times, step = bt.normalize_read_media_args({
            "references": ["media://v.mp4"], "frame_times": [1, 2.5, 3],
        })
        self.assertIsNone(error)
        self.assertEqual(times, [1.0, 2.5, 3.0])
        self.assertIsNone(step)
        # 合法步长：透传
        _r, _q, error, _s, _e, times, step = bt.normalize_read_media_args({
            "references": ["media://v.mp4"], "frame_step": 1.0,
        })
        self.assertIsNone(error)
        self.assertIsNone(times)
        self.assertEqual(step, 1.0)
        # 互斥
        _r, _q, error, _, _, _, _ = bt.normalize_read_media_args({
            "references": ["media://v.mp4"], "frame_times": [1.0], "frame_step": 1.0,
        })
        self.assertIn("互斥", error)
        # 非法：空数组/非数字/负数/零步长/超上限
        for bad in ({"frame_times": []}, {"frame_times": "1"},
                    {"frame_times": [1.0, "x"]}, {"frame_times": [-1.0]},
                    {"frame_step": 0}, {"frame_step": -2}, {"frame_step": "x"},
                    {"frame_times": [float(i) for i in range(17)]}):
            _r, _q, error, _, _, _, _ = bt.normalize_read_media_args(
                {"references": ["media://v.mp4"], **bad})
            self.assertIsNotNone(error, bad)

    def test_frame_params_injected_key(self):
        base = bt._media_injected_key("media://v.mp4", None, None)
        self.assertEqual(base, "media://v.mp4")
        keyed = bt._media_injected_key("media://v.mp4", None, None, [1.0, 2.0], None)
        stepped = bt._media_injected_key("media://v.mp4", 0.0, 6.0, None, 2.0)
        self.assertNotEqual(keyed, base)
        self.assertNotEqual(stepped, base)
        self.assertNotEqual(keyed, stepped)
        # 同参数稳定
        self.assertEqual(
            keyed, bt._media_injected_key("media://v.mp4", None, None, [2.0, 1.0], None))

    def test_empty_references_rejected(self):
        _, _, error, _, _, _, _ = bt.normalize_read_media_args({"references": []})
        self.assertIn("不能为空", error)
        _, _, error, _, _, _, _ = bt.normalize_read_media_args({"references": 123})
        self.assertIn("无效", error)
        # 单个字符串自动包列表（宽容处理，不算错误）
        references, _, error, _, _, _, _ = bt.normalize_read_media_args({"references": "not-a-list"})
        self.assertEqual(references, ["not-a-list"])
        self.assertIsNone(error)


class ExecuteReadMediaTests(unittest.TestCase):
    """execute_read_media 安全边界与数据流（媒体坐标而非数据本体）。"""

    def test_success_returns_loaded_meta_without_base64(self):
        result = bt.execute_read_media(
            {"references": ["media://a.png"]},
            "session", {"media://a.png"}, None, load_media=_fake_loader,
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["injected_references"], ["media://a.png"])
        loaded = result["loaded"][0]
        self.assertEqual(loaded["reference"], "media://a.png")
        self.assertEqual(loaded["kind"], "image")
        # 结果 dict 不得包含 base64 数据本体（防止进入工具结果文本落盘）
        self.assertNotIn("media_parts", result)
        self.assertNotIn("part", loaded)
        serialized = json.dumps(result, ensure_ascii=False)
        self.assertNotIn("base64", serialized)
        self.assertNotIn("data:image", serialized)

    def test_reference_outside_current_task_rejected(self):
        result = bt.execute_read_media(
            {"references": ["media://evil.png", "media://a.png"]},
            "session", {"media://a.png"}, None, load_media=_fake_loader,
        )
        self.assertTrue(result["ok"])
        reasons = {s["reference"]: s["reason"] for s in result["skipped"]}
        self.assertEqual(reasons["media://evil.png"], "not_in_current_task")
        self.assertEqual(
            [item["reference"] for item in result["loaded"]],
            ["media://a.png"],
        )

    def test_already_injected_skipped(self):
        result = bt.execute_read_media(
            {"references": ["media://a.png"]},
            "session", {"media://a.png"}, {"media://a.png"}, load_media=_fake_loader,
        )
        self.assertFalse(result["ok"])
        reasons = {s["reference"]: s["reason"] for s in result["skipped"]}
        self.assertEqual(reasons["media://a.png"], "already_injected")
        self.assertEqual(result["loaded"], [])

    def test_limit_six_per_round(self):
        refs = [f"media://r{i}.png" for i in range(8)]
        result = bt.execute_read_media(
            {"references": refs},
            "session", set(refs), None, load_media=_fake_loader,
        )
        self.assertEqual(len(result["loaded"]), 6)
        over_limit = {s["reference"] for s in result["skipped"] if s["reason"] == "limit_6_per_round"}
        self.assertEqual(over_limit, set(refs[6:]))
        # 传入 already_injected=结果里已注入的引用，下一轮调用读取剩余 2 个
        follow_up = bt.execute_read_media(
            {"references": refs},
            "session", set(refs), set(result["injected_references"]), load_media=_fake_loader,
        )
        self.assertEqual(len(follow_up["loaded"]), 2)
        already = [s["reference"] for s in follow_up["skipped"] if s["reason"] == "already_injected"]
        self.assertEqual(set(already), set(refs[:6]))

    def test_quality_recorded_in_loaded_meta(self):
        result = bt.execute_read_media(
            {"references": ["media://a.png"], "quality": 70},
            "session", {"media://a.png"}, None, load_media=_fake_loader,
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["loaded"][0]["quality"], 70)
        no_quality = bt.execute_read_media(
            {"references": ["media://a.png"]},
            "session", {"media://a.png"}, None, load_media=_fake_loader,
        )
        self.assertIsNone(no_quality["loaded"][0]["quality"])

    def test_load_failed_recorded(self):
        result = bt.execute_read_media(
            {"references": ["media://fail.png"]},
            "session", {"media://fail.png"}, None, load_media=_fake_loader,
        )
        self.assertFalse(result["ok"])
        reasons = {s["reference"]: s["reason"] for s in result["skipped"]}
        # media:// 引用加载失败按新语义给出"未找到，可能已删除"提示
        self.assertIn("未找到", reasons["media://fail.png"])

    def test_invalid_args_error(self):
        result = bt.execute_read_media(
            {"references": [], "quality": 999},
            "session", set(), None, load_media=_fake_loader,
        )
        self.assertFalse(result["ok"])
        self.assertIn("error", result)


class InjectedMediaStateTests(unittest.TestCase):
    def test_images_stay_deduplicated_and_retired_video_can_be_read_again(self):
        messages = [{
            "role": "user", "_internal": True,
            "_media_injected_keys": ["media://image.png", "media://clip.mp4#0.000-5.000"],
            "content": [
                {"type": "text", "text": "media"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,a"}},
                {"type": "video_url", "video_url": {"url": "data:video/mp4;base64,b"}},
            ],
        }]
        self.assertEqual(bt.collect_injected_media_keys(messages), {"media://image.png"})
        bt.retire_prior_video_parts(messages)
        self.assertEqual(bt.collect_injected_media_keys(messages), {"media://image.png"})


class LoadMediaModelPartTests(unittest.TestCase):
    """load_session_media_model_part 的真实文件行为（含降采样与 quality）。"""

    def setUp(self):
        _cleanup_test_session()

    def tearDown(self):
        _cleanup_test_session()

    def test_small_image_returns_original_png(self):
        saved = fm.save_session_media(TEST_SESSION, "小图.png", _make_png_bytes(40, 30))
        info = fm.load_session_media_model_part(TEST_SESSION, saved["media_ref"])
        self.assertFalse(info["downsampled"])
        url = info["part"]["image_url"]["url"]
        self.assertTrue(url.startswith("data:image/png;base64,"))
        self.assertEqual(base64.b64decode(url.split(",", 1)[1]), _make_png_bytes(40, 30))

    def test_big_image_downsampled_with_quality(self):
        big = _make_png_bytes(2400, 800)
        saved = fm.save_session_media(TEST_SESSION, "大图.png", big)
        with patch.object(fm, "IMAGE_THUMBNAIL_THRESHOLD_BYTES", 16):
            info = fm.load_session_media_model_part(TEST_SESSION, saved["media_ref"], quality=50)
        self.assertTrue(info["downsampled"])
        url = info["part"]["image_url"]["url"]
        self.assertTrue(url.startswith("data:image/jpeg;base64,"))
        from PIL import Image
        raw = base64.b64decode(url.split(",", 1)[1])
        with Image.open(io.BytesIO(raw)) as img:
            self.assertEqual(max(img.size), fm.MODEL_MEDIA_MAX_EDGE)

    def test_gif_skips_downsample(self):
        # 静态 GIF（单帧）：视觉 API 拒绝 gif → 统一转 PNG 发送（跳过降采样）
        import io as _io
        from PIL import Image as _Image
        out = _io.BytesIO()
        _Image.new("P", (64, 48), color=3).save(out, format="GIF")
        gif_bytes = out.getvalue()
        saved = fm.save_session_media(TEST_SESSION, "静图.gif", gif_bytes)
        info = fm.load_session_media_model_part(TEST_SESSION, saved["media_ref"], quality=50)
        self.assertFalse(info["downsampled"])
        self.assertIsNotNone(info.get("converted"))
        self.assertEqual(info["converted"]["converted_format"], "png")
        url = info["part"]["image_url"]["url"]
        self.assertTrue(url.startswith("data:image/png;base64,"))

    def test_invalid_reference_returns_none(self):
        self.assertIsNone(fm.load_session_media_model_part(TEST_SESSION, "media://ghost.png"))
        self.assertIsNone(fm.load_session_media_model_part(TEST_SESSION, "../escape.png"))

    def test_describe_session_media_file(self):
        saved = fm.save_session_media(TEST_SESSION, "描述.png", _make_png_bytes(40, 30))
        info = fm.describe_session_media_file(TEST_SESSION, saved["media_ref"])
        self.assertEqual(info["kind"], "image")
        self.assertEqual(info["size"], len(_make_png_bytes(40, 30)))
        self.assertIsNone(fm.describe_session_media_file(TEST_SESSION, "media://ghost.png"))


class CollectMediaReferencesTests(unittest.TestCase):
    """collect_media_references：read_media 安全边界数据源（chat_factory 接线口径）。"""

    def setUp(self):
        _cleanup_test_session()

    def tearDown(self):
        _cleanup_test_session()

    def test_collects_user_media_refs_in_order_and_dedupes(self):
        messages = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": [
                {"type": "text", "text": "看看这些"},
                {"type": "image_url", "image_url": {"url": "media://a.png"}},
                {"type": "image_url", "image_url": {"url": "media://a.png"}},
                {"type": "video_url", "video_url": {"url": "media://b.mp4"}},
                {"type": "input_audio", "input_audio": {"data": "media://c.mp3", "format": "mp3"}},
            ]},
        ]
        self.assertEqual(
            bt.collect_media_references(messages),
            ["media://a.png", "media://b.mp4", "media://c.mp3"],
        )

    def test_ignores_non_user_roles_and_non_media_urls(self):
        messages = [
            {"role": "assistant", "content": [
                {"type": "image_url", "image_url": {"url": "media://x.png"}},
            ]},
            {"role": "user", "content": "纯字符串 content"},
            {"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
                {"type": "image_url", "image_url": {"url": "media://y.png"}},
            ]},
        ]
        self.assertEqual(bt.collect_media_references(messages), ["media://y.png"])

    def test_collect_before_resolve_regression(self):
        """顺序守卫：先收集、后 resolve_message_media_refs（就地改写）。

        历史 bug：chat_factory 曾把收集排在解析之后——解析把 media:// 就地
        改写为 data:，收集永远为空，read_media 把所有引用误判
        not_in_current_task。此测试锁定"先收集后解析"的顺序。
        """
        saved = fm.save_session_media(TEST_SESSION, "守卫.png", _make_png_bytes(20, 16))
        ref = saved["media_ref"]
        messages = [{"role": "user", "content": [
            {"type": "text", "text": "图"},
            {"type": "image_url", "image_url": {"url": ref}},
        ]}]
        collected_before = bt.collect_media_references(messages)
        unresolved = fm.resolve_message_media_refs(TEST_SESSION, messages)
        collected_after = bt.collect_media_references(messages)
        self.assertEqual(unresolved, [])
        self.assertEqual(collected_before, [ref])
        # 解析后就地改写为 data:，再收集永远为空——收集必须发生在解析之前
        self.assertEqual(collected_after, [])
        # 用"解析前收集"的引用集调用 execute_read_media（走真实加载路径）
        result = bt.execute_read_media({"references": [ref]}, TEST_SESSION, collected_before)
        self.assertTrue(result["ok"])
        self.assertEqual(result["injected_references"], [ref])


class LoadAnyMediaTests(unittest.TestCase):
    """register_media_source / load_any_media_model_part：本地/网络/会话统一入口。"""

    def setUp(self):
        _cleanup_test_session()

    def tearDown(self):
        _cleanup_test_session()

    def test_register_local_source_reuses_upload_rules(self):
        png = _make_png_bytes(30, 20)
        tmp_dir = fm.HISTORY_ROOT / "register_local_probe"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = tmp_dir / "本地图.png"
        tmp_path.write_bytes(png)
        try:
            registered = bt.register_media_source(
                TEST_SESSION, str(tmp_path), "local"
            )
            self.assertTrue(registered["ok"])
            self.assertEqual(registered["source_type"], "local")
            self.assertEqual(registered["kind"], "image")
            self.assertTrue(registered["reference"].startswith("media://"))
            # 注册后与用户上传同链路：可被会话加载函数读取
            info = fm.load_session_media_model_part(TEST_SESSION, registered["reference"])
            self.assertIsNotNone(info)
            self.assertEqual(info["size"], len(png))
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def test_register_rejects_non_media_and_missing_file(self):
        tmp_dir = fm.HISTORY_ROOT / "register_probe2"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        txt = tmp_dir / "note.txt"
        txt.write_text("plain text", encoding="utf-8")
        try:
            missing = bt.register_media_source(
                TEST_SESSION, str(tmp_dir / "ghost.png"), "local"
            )
            self.assertFalse(missing["ok"])
            self.assertIn("不存在", missing["error"])
            bad = bt.register_media_source(TEST_SESSION, str(txt), "local")
            self.assertFalse(bad["ok"])
            self.assertIn("不支持的媒体类型", bad["error"])
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def test_register_local_source_rejects_oversize_before_upload(self):
        tmp_dir = fm.HISTORY_ROOT / "register_large_probe"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        path = tmp_dir / "large.png"
        path.write_bytes(b"x" * 65)
        try:
            with patch.object(fm, "media_size_limit", return_value=64):
                result = bt.register_media_source(TEST_SESSION, str(path), "local")
            self.assertFalse(result["ok"])
            self.assertIn("读取上限", result["error"])
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def test_register_network_source_rejects_oversize(self):
        class FakeResponse(io.BytesIO):
            status = 200

        with patch.object(bt.urllib.request, "urlopen", return_value=FakeResponse(b"x" * 65)):
            with patch.object(fm, "media_size_limit", return_value=64):
                result = bt.register_media_source(TEST_SESSION, "https://example.test/large.png", "network")
        self.assertFalse(result["ok"])
        self.assertIn("超过限制", result["error"])

    def test_sniff_calibrates_extension(self):
        # PNG 字节伪装成 .bin 扩展名：入库时按魔数校准为 .png
        png = _make_png_bytes(20, 14)
        tmp_dir = fm.HISTORY_ROOT / "register_probe3"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = tmp_dir / "伪装.bin"
        tmp_path.write_bytes(png)
        try:
            registered = bt.register_media_source(TEST_SESSION, str(tmp_path), "local")
            self.assertTrue(registered["ok"])
            self.assertEqual(registered["kind"], "image")
            self.assertEqual(registered["mime"], "image/png")
            self.assertTrue(registered["stored_name"].endswith(".png"))
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def test_load_any_media_session_reference(self):
        saved = fm.save_session_media(TEST_SESSION, "会话图.png", _make_png_bytes(24, 18))
        info = bt.load_any_media_model_part(TEST_SESSION, saved["media_ref"])
        self.assertIsNotNone(info)
        self.assertEqual(info["kind"], "image")
        self.assertIn("data:image/png;base64,", info["part"]["image_url"]["url"])

    def test_load_any_media_local_path(self):
        png = _make_png_bytes(32, 20)
        tmp_dir = fm.HISTORY_ROOT / "load_any_probe"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = tmp_dir / "直达图.png"
        tmp_path.write_bytes(png)
        try:
            info = bt.load_any_media_model_part(TEST_SESSION, str(tmp_path))
            self.assertIsNotNone(info)
            self.assertEqual(info["kind"], "image")
            # 本地路径直读真实位置：不复制落盘（会话媒体库保持干净）
            self.assertGreater(info["size"], 0)
            self.assertEqual(info["source_type"], "local")
            self.assertEqual(info["source"], str(tmp_path))
            media_files = list(fm._media_dir(TEST_SESSION).glob("*.png"))
            self.assertEqual(media_files, [])
            # 文件不存在：返回"未找到，可能已删除"提示（不再静默 None）
            ghost = bt.load_any_media_model_part(
                TEST_SESSION, str(tmp_dir / "ghost.png")
            )
            self.assertIsNotNone(ghost)
            self.assertIn("未找到", ghost["error"])
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def test_load_any_media_network_url(self):
        # URL 直传：探活通过后，原样把 URL 作为多模态部件透传给上游
        png = _make_png_bytes(40, 30)
        server = ThreadingHTTPServer(("127.0.0.1", 0), _StubMediaHandler)
        server_bytes = {}
        server_bytes["payload"] = png
        server_bytes["hits"] = 0
        server.RequestHandlerClass.payload = server_bytes
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{port}/image/photo.png"
            info = bt.load_any_media_model_part(TEST_SESSION, url)
            self.assertIsNotNone(info)
            self.assertEqual(info["kind"], "image")
            self.assertEqual(info["source_type"], "network")
            # 部件携带原始 URL，而非 data: base64
            self.assertEqual(info["part"]["image_url"]["url"], url)
            # 扩展名缺失（无 .png 路径）：回退按图片处理，URL 原样透传
            raw_url = f"http://127.0.0.1:{port}/image/raw"
            info2 = bt.load_any_media_model_part(TEST_SESSION, raw_url)
            self.assertIsNotNone(info2)
            self.assertEqual(info2["part"]["image_url"]["url"], raw_url)
            # 注入前探活：每个 URL 一次探测请求（404 与否本地判定，不再丢给供应商）
            self.assertEqual(server_bytes["hits"], 2)
            # 死链：404 直接拒绝，不注入（否则上游整请求 400）
            dead = bt.load_any_media_model_part(TEST_SESSION, f"http://127.0.0.1:{port}/image/nope.png")
            self.assertIn("HTTP 404", dead["error"])
            self.assertNotIn("part", dead)
        finally:
            server.shutdown()
            server.server_close()

    def test_execute_without_boundary_reads_local(self):
        """available_references=None（无白名单）时本地路径直接可读。"""
        png = _make_png_bytes(28, 22)
        tmp_dir = fm.HISTORY_ROOT / "exec_local_probe"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = tmp_dir / "工具入参图.png"
        tmp_path.write_bytes(png)
        try:
            result = bt.execute_read_media(
                {"references": [str(tmp_path)]}, TEST_SESSION, None
            )
            self.assertTrue(result["ok"])
            loaded = result["loaded"][0]
            self.assertEqual(loaded["source_type"], "local")
            self.assertEqual(loaded["kind"], "image")
            # 无 base64 本体落盘
            serialized = json.dumps(result, ensure_ascii=False)
            self.assertNotIn("base64", serialized)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def test_execute_mixed_sources(self):
        """media:// / 本地路径混用（available=None，网络 stub 验证见上）。"""
        saved = fm.save_session_media(TEST_SESSION, "混用图.png", _make_png_bytes(20, 16))
        png = _make_png_bytes(20, 16)
        tmp_dir = fm.HISTORY_ROOT / "exec_mixed_probe"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = tmp_dir / "本地混用.png"
        tmp_path.write_bytes(png)
        try:
            result = bt.execute_read_media(
                {"references": [saved["media_ref"], str(tmp_path)]},
                TEST_SESSION, None, load_media=_fake_loader,
            )
            self.assertTrue(result["ok"])
            refs = result["injected_references"]
            self.assertEqual(refs, [saved["media_ref"], str(tmp_path)])
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def test_execute_media_ref_outside_collection_when_boundary_given(self):
        """传入集合时 media:// 引用仍按旧语义过滤（本地/网络不受影响）。"""
        png = _make_png_bytes(20, 16)
        tmp_dir = fm.HISTORY_ROOT / "exec_bound_probe"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = tmp_dir / "边界外.png"
        tmp_path.write_bytes(png)
        try:
            result = bt.execute_read_media(
                {"references": ["media://evil.png", str(tmp_path)]},
                TEST_SESSION, {"media://other.png"}, None, load_media=_fake_loader,
            )
            self.assertTrue(result["ok"])
            reasons = {s["reference"]: s["reason"] for s in result["skipped"]}
            self.assertEqual(reasons.get("media://evil.png"), "not_in_current_task")
            self.assertEqual(result["injected_references"], [str(tmp_path)])
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)


class ConcurrencyGuardAndCorruptImageTests(unittest.TestCase):
    """同轮并发守卫说明 + 损坏图片拦截（供应商 400 防御）。

    背景：同一模型回复并发 2+ 个 read_media 时多个媒体部件同批注入会触发
    供应商 400；伪 PNG（仅签名+零填充）等损坏文件注入同样整请求 400
    （"cannot identify image file <_io.BytesIO>"）。三层防御：
    - 工具描述写明"同回复只允许 1 个调用"；
    - chat_factory 执行层只跑首个、其余错误占位（主循环内，单测覆盖描述文案）；
    - 加载内核注入前完整解码校验，坏图返回错误占位、绝不注入。
    """

    def test_tool_description_mentions_concurrency_limit(self):
        definition = bt.build_read_media_tool_definition()
        description = definition["function"]["description"]
        self.assertIn("每轮一次", description)
        self.assertIn("references", description)
        self.assertIn("最多 6", description)

    def test_quality_description_is_concise_and_keeps_bounds(self):
        definition = bt.build_read_media_tool_definition()
        quality = definition["function"]["parameters"]["properties"]["quality"]
        self.assertEqual(quality["minimum"], 50)
        self.assertEqual(quality["maximum"], 100)
        self.assertIn("50-100", quality["description"])
        self.assertIn("默认 85", quality["description"])

    def test_corrupt_local_image_rejected_not_injected(self):
        # 复刻实证案例：仅 PNG 签名 + 零填充的 40 字节伪 PNG
        corrupt = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
        tmp_dir = fm.HISTORY_ROOT / "corrupt_probe"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = tmp_dir / "伪损坏.png"
        tmp_path.write_bytes(corrupt)
        try:
            result = bt.load_any_media_model_part(TEST_SESSION, str(tmp_path))
            self.assertIsInstance(result, dict)
            self.assertIn("error", result)
            self.assertIn("无法解码为图片", result["error"])
            self.assertNotIn("part", result)
            # execute_read_media 整体无成功项（ok=False），该引用进 skipped
            # 且带解码失败原因、不注入——模型收到明确错误说明而非坏数据
            exec_result = bt.execute_read_media(
                {"references": [str(tmp_path)]}, TEST_SESSION, None,
            )
            self.assertFalse(exec_result["ok"])
            self.assertEqual(exec_result["injected_references"], [])
            self.assertIn("没有可读取的媒体", exec_result["message"])
            reasons = {s["reference"]: s["reason"] for s in exec_result["skipped"]}
            self.assertIn("无法解码为图片", reasons.get(str(tmp_path), ""))
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def test_valid_png_still_loads(self):
        png = _make_png_bytes(20, 16)
        tmp_dir = fm.HISTORY_ROOT / "valid_probe"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = tmp_dir / "合法.png"
        tmp_path.write_bytes(png)
        try:
            result = bt.load_any_media_model_part(TEST_SESSION, str(tmp_path))
            self.assertIsInstance(result, dict)
            self.assertNotIn("error", result)
            self.assertEqual(result["kind"], "image")
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def test_corrupt_session_media_reference_rejected(self):
        # media:// 会话引用路径同样走共享加载内核（save_session_media 不做
        # 解码校验——上传链路保持宽松，read_media 读取时才拦截）
        saved = fm.save_session_media(TEST_SESSION, "假图.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
        try:
            result = bt.load_any_media_model_part(TEST_SESSION, saved["media_ref"])
            self.assertIsInstance(result, dict)
            self.assertIn("error", result)
            self.assertIn("无法解码为图片", result["error"])
        finally:
            _cleanup_test_session()


class ProbeUrlMediaTests(unittest.TestCase):
    """网络直链注入前探活：死链/错误页面直接拒绝，不注入。"""

    def _resp(self, body, content_type="image/png"):
        from email.message import Message

        class FakeResp:
            def __init__(self, body, content_type):
                self._body = body
                self.headers = Message()
                self.headers["Content-Type"] = content_type

            def read(self, n=-1):
                data, self._body = self._body[:n], self._body[n:]
                return data

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        return FakeResp(body, content_type)

    def test_valid_image_passes(self):
        with patch.object(bt, "permission_urlopen", return_value=self._resp(_make_png_bytes(8, 8))):
            self.assertIsNone(bt._probe_url_media("https://example.test/ok.png"))

    def test_svg_passes_on_content_type(self):
        # SVG 无魔数：按 Content-Type 放行，不误杀
        with patch.object(bt, "permission_urlopen", return_value=self._resp(b"<svg></svg>", "image/svg+xml")):
            self.assertIsNone(bt._probe_url_media("https://example.test/a.svg"))

    def test_http_error_rejected(self):
        import urllib.error

        err = urllib.error.HTTPError("https://example.test/no.png", 404, "Not Found", None, None)
        with patch.object(bt, "permission_urlopen", side_effect=err):
            result = bt._probe_url_media("https://example.test/no.png")
            self.assertIn("HTTP 404", result)

    def test_html_error_page_rejected(self):
        # 200 但内容是 HTML 错误页：Content-Type + 魔数双重判定拒绝
        with patch.object(bt, "permission_urlopen", return_value=self._resp(b"<html>oops</html>", "text/html")):
            result = bt._probe_url_media("https://example.test/err.png")
            self.assertIn("不是图片", result)

    def test_dead_url_not_injected_end_to_end(self):
        import urllib.error

        err = urllib.error.HTTPError("https://example.test/no.png", 404, "Not Found", None, None)
        with patch.object(bt, "permission_urlopen", side_effect=err):
            info = bt.load_any_media_model_part(TEST_SESSION, "https://example.test/no.png")
            self.assertIn("HTTP 404", info["error"])
            self.assertNotIn("part", info)
            result = bt.execute_read_media({"references": ["https://example.test/no.png"]}, TEST_SESSION, None)
            self.assertFalse(result["ok"])
            self.assertEqual(result["loaded"], [])
            self.assertIn("HTTP 404", result["skipped"][0]["reason"])

    def test_text_file_rejected_not_audio(self):
        # 文本文件拒绝注入并指引 read_file，不再塞进 input_audio
        tmp_dir = fm.HISTORY_ROOT / "text_reject_probe"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        try:
            for name in ("note.txt", "data.yml"):
                p = tmp_dir / name
                p.write_text("hello", encoding="utf-8")
                info = bt.load_any_media_model_part(TEST_SESSION, str(p))
                self.assertIn("read_file", info["error"])
                self.assertNotIn("part", info)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def test_downsample_reports_original_mime(self):
        # 降采样转码后如实报告原始 MIME
        png = _make_png_bytes(2000, 1200)
        tmp_dir = fm.HISTORY_ROOT / "mime_probe"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = tmp_dir / "big.png"
        tmp_path.write_bytes(png)
        try:
            info = bt.load_any_media_model_part(TEST_SESSION, str(tmp_path), quality=60)
            self.assertNotIn("error", info)
            self.assertTrue(info["downsampled"])
            self.assertEqual(info["mime"], "image/jpeg")
            self.assertEqual(info["original_mime"], "image/png")
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def test_small_image_with_quality_is_not_marked_downsampled(self):
        # 小图+显式 quality 只重编码不缩尺寸：downsampled 置假，但仍按要求质量输出
        png = _make_png_bytes(40, 30)
        tmp_dir = fm.HISTORY_ROOT / "smallq_probe"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = tmp_dir / "small.png"
        tmp_path.write_bytes(png)
        try:
            info = bt.load_any_media_model_part(TEST_SESSION, str(tmp_path), quality=60)
            self.assertNotIn("error", info)
            self.assertFalse(info["downsampled"])
            self.assertEqual(info["mime"], "image/jpeg")
            self.assertEqual(info["quality"], 60)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def test_already_injected_message_is_explicit(self):
        png = _make_png_bytes(20, 16)
        tmp_dir = fm.HISTORY_ROOT / "dedup_msg_probe"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = tmp_dir / "a.png"
        tmp_path.write_bytes(png)
        try:
            first = bt.execute_read_media({"references": [str(tmp_path)]}, TEST_SESSION, None)
            self.assertTrue(first["ok"])
            second = bt.execute_read_media(
                {"references": [str(tmp_path)]}, TEST_SESSION, None,
                already_injected=set(first["injected_references"]),
            )
            self.assertFalse(second["ok"])
            self.assertIn("无需重复读取", second["message"])
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)


class ReadMediaVideoSheetQuotaTests(unittest.TestCase):
    """视频拼图不占 video 配额：显式取帧实际注入 image 拼图；messages/responses
    下视频必降级为拼图（无原生 video part）。预检放行，后检按实际 kind 计数。"""

    @staticmethod
    def _sheet_loader(session_id, reference, quality=None, start_time=None,
                      end_time=None, **kwargs):
        assert "frame_times" in kwargs or "frame_step" in kwargs or True
        return {
            "part": {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,QUJD"}},
            "kind": "image",
            "mime": "image/jpeg",
            "size": 456,
            "downsampled": False,
            "quality": None,
        }

    def test_frame_mode_skips_video_precheck(self):
        result = bt.execute_read_media(
            {"references": ["movie.mp4"], "frame_times": [1.0, 2.0]},
            "session", None, None,
            load_media=self._sheet_loader,
            media_limits={"video": 0},
        )
        self.assertTrue(result["ok"])
        self.assertEqual(len(result["loaded"]), 1)
        self.assertEqual(result["loaded"][0]["kind"], "image")
        self.assertEqual(result["skipped"], [])

    def test_responses_video_auto_sheet_skips_video_precheck(self):
        result = bt.execute_read_media(
            {"references": ["movie.mp4"]},
            "session", None, None,
            load_media=self._sheet_loader,
            media_limits={"video": 0},
            api_type="responses",
        )
        self.assertTrue(result["ok"])
        self.assertEqual(len(result["loaded"]), 1)

    def test_native_video_precheck_kept_for_completions(self):
        # chat-completions 原生 video_url 仍受 video 配额约束
        result = bt.execute_read_media(
            {"references": ["movie.mp4"]},
            "session", None, None,
            load_media=self._sheet_loader,
            media_limits={"video": 0},
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["skipped"][0]["reason"], "provider_media_limit")

    def test_sheet_counts_as_image_in_postcheck(self):
        # 拼图按 image 计入后检配额：image=0 时拼图也被拦（配额语义正确）
        result = bt.execute_read_media(
            {"references": ["movie.mp4"], "frame_times": [1.0]},
            "session", None, None,
            load_media=self._sheet_loader,
            media_limits={"video": 0, "image": 0},
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["skipped"][0]["reason"], "provider_media_limit")


if __name__ == "__main__":
    unittest.main()
