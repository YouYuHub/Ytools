# -*- coding: utf-8 -*-
"""视频拒收自动降级：供应商 400 命中视频签名时，内联视频部件转关键帧拼图后重发。

覆盖：签名匹配/误触发、clip 字节自包含抽帧、http 直链跳过、超大跳过、
无视频部件、无循环（转换后二次调用返回 None）。
"""
import base64
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, __import__("os").path.dirname(__import__("os").path.dirname(__import__("os").path.abspath(__file__))))

from util import media_limits as ml
from memory import file_memory as fm


def _make_clip_bytes(seconds: float = 4.0) -> bytes | None:
    ffmpeg = fm._locate_ffmpeg()
    if ffmpeg is None:
        return None
    try:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "clip.mp4"
            proc = subprocess.run(
                [ffmpeg, "-y", "-f", "lavfi", "-i",
                 f"testsrc=duration={seconds}:size=96x64:rate=10",
                 "-pix_fmt", "yuv420p", str(out)],
                capture_output=True, timeout=60,
            )
            if proc.returncode != 0:
                return None
            return out.read_bytes()
    except (OSError, subprocess.TimeoutExpired):
        return None


def _video_messages(clip_b64: str):
    return [{
        "role": "user",
        "content": [
            {"type": "text", "text": "看下视频"},
            {"type": "video_url", "video_url": {"url": f"data:video/mp4;base64,{clip_b64}"}},
        ],
    }]


class VideoDowngradeSignatureTests(unittest.TestCase):
    def test_positive_signatures(self):
        for text in (
            "invalid_parameter_error: The video file is too short.",
            "Invalid video file",
            "Failed to load video",
            "unsupported video format",
            "video not supported",
            "cannot decode video stream",
        ):
            self.assertTrue(ml.video_rejected_error(text), text)

    def test_negative_signatures(self):
        for text in ("", None, "rate limit exceeded", "context length exceeded",
                     "invalid image", "audio too short", "Internal Server Error"):
            self.assertFalse(ml.video_rejected_error(text), text)


class VideoDowngradeConvertTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.clip = _make_clip_bytes()

    def test_convert_clip_to_sheet(self):
        if self.clip is None:
            self.skipTest("需要可用的 ffmpeg")
        b64 = base64.b64encode(self.clip).decode("ascii")
        out = ml.downgrade_video_on_error(
            "invalid_parameter_error: The video file is too short.",
            _video_messages(b64))
        self.assertIsNotNone(out)
        parts = out[0]["content"]
        self.assertEqual(parts[0]["type"], "text")
        self.assertEqual(parts[1]["type"], "image_url")
        self.assertTrue(parts[1]["image_url"]["url"].startswith("data:image/jpeg;base64,"))
        # 原消息不动（deepcopy 语义）
        # 无循环：转换后消息再调一次返回 None
        self.assertIsNone(ml.downgrade_video_on_error(
            "invalid_parameter_error: The video file is too short.", out))

    def test_no_match_returns_none(self):
        if self.clip is None:
            self.skipTest("需要可用的 ffmpeg")
        b64 = base64.b64encode(self.clip).decode("ascii")
        # 签名不对
        self.assertIsNone(ml.downgrade_video_on_error("rate limit", _video_messages(b64)))
        # 无视频部件
        self.assertIsNone(ml.downgrade_video_on_error(
            "invalid video", [{"role": "user", "content": [{"type": "text", "text": "hi"}]}]))
        # http 直链视频不可转换
        msgs = [{"role": "user", "content": [
            {"type": "video_url", "video_url": {"url": "https://example.com/v.mp4"}}]}]
        self.assertIsNone(ml.downgrade_video_on_error("invalid video", msgs))

    def test_oversized_and_corrupt_skipped(self):
        big = ml._VIDEO_DOWNGRADE_MAX_BYTES + 1
        msgs = _video_messages(base64.b64encode(b"x" * 64).decode("ascii"))
        # 用超大占位替换：直接测守卫（避免构造 200MB 真数据，用 patch 缩上限）
        import unittest.mock as mock
        with mock.patch.object(ml, "_VIDEO_DOWNGRADE_MAX_BYTES", 10):
            self.assertIsNone(ml.downgrade_video_on_error("invalid video", msgs))
        # 损坏字节：抽帧失败 → None（原错误透出）
        bad = _video_messages(base64.b64encode(b"not-a-video" * 100).decode("ascii"))
        self.assertIsNone(ml.downgrade_video_on_error("invalid video", bad))


if __name__ == "__main__":
    unittest.main()
