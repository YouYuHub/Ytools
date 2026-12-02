"""内容指纹行尾归一化 + eol_style 检测。

- _content_hash：CRLF/CR/LF/mixed 同内容 → 同一指纹；内容不同 → 指纹不同。
- read_file 返回 eol_style（CRLF/CR/LF/mixed/none）。
- write_file 返回写入内容的 eol_style。
- edit_file/write_file 的 expected_hash 跨行尾校验通过（仅行尾变化不误报）。
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from factory.agent_runtime import builtin_tools as bt


class ContentHashEolTests(unittest.TestCase):
    def test_same_content_different_eol_same_hash(self):
        base = bt._content_hash("a\nb\n")
        self.assertEqual(bt._content_hash("a\r\nb\r\n"), base)
        self.assertEqual(bt._content_hash("a\rb\r"), base)
        self.assertEqual(bt._content_hash("a\r\nb\n"), base)
        self.assertEqual(bt._content_hash("a\nb\r"), base)

    def test_different_content_different_hash(self):
        self.assertNotEqual(bt._content_hash("a\nb\n"), bt._content_hash("a\nc\n"))
        self.assertNotEqual(bt._content_hash("a\nb\n"), bt._content_hash("a\nb"))
        # 非换行空白仍参与指纹（只归一化行尾，不归一化内容）
        self.assertNotEqual(bt._content_hash("a\nb\n"), bt._content_hash("a \nb\n"))
        self.assertNotEqual(bt._content_hash("a\nb\n"), bt._content_hash("a\t\nb\n"))

    def test_hash_format_stable(self):
        digest = bt._content_hash("hello\r\nworld\r\n")
        self.assertEqual(len(digest), 16)
        self.assertRegex(digest, r"^[0-9a-f]{16}$")

    def test_detect_eol_style(self):
        self.assertEqual(bt._detect_eol_style("a\nb\n"), "LF")
        self.assertEqual(bt._detect_eol_style("a\r\nb\r\n"), "CRLF")
        self.assertEqual(bt._detect_eol_style("a\rb\r"), "CR")
        self.assertEqual(bt._detect_eol_style("a\r\nb\n"), "mixed")
        self.assertEqual(bt._detect_eol_style("a\nb\r"), "mixed")
        self.assertEqual(bt._detect_eol_style("single line"), "none")
        self.assertEqual(bt._detect_eol_style(""), "none")


class EolStyleResultTests(unittest.TestCase):
    def _write(self, path, data: bytes):
        with open(path, "wb") as handle:
            handle.write(data)
        return str(path)

    def test_read_file_reports_eol_style(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            cases = [
                ("lf.txt", b"a\nb\n", "LF"),
                ("crlf.txt", b"a\r\nb\r\n", "CRLF"),
                ("cr.txt", b"a\rb\r", "CR"),
                ("mixed.txt", b"a\r\nb\n", "mixed"),
                ("none.txt", b"single", "none"),
            ]
            for name, data, style in cases:
                with self.subTest(name=name):
                    result = bt.execute_read_file({"path": self._write(f"{tmp}/{name}", data)})
                    self.assertEqual(result["eol_style"], style)

    def test_read_file_hash_eol_insensitive(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            lf = bt.execute_read_file({"path": self._write(f"{tmp}/a.txt", b"x\ny\n")})
            crlf = bt.execute_read_file({"path": self._write(f"{tmp}/b.txt", b"x\r\ny\r\n")})
            self.assertEqual(lf["content_hash"], crlf["content_hash"])

    def test_write_file_reports_eol_style(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            result = bt.execute_write_file({
                "path": f"{tmp}/w.txt", "content": "a\r\nb\r\n", "mode": "create",
            })
            self.assertEqual(result["eol_style"], "CRLF")
            self.assertEqual(result["content_hash"], bt._content_hash("a\nb\n"))

    def test_edit_file_expected_hash_survives_eol_only_change(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write(f"{tmp}/e.txt", b"TARGET\ntail\n")
            first = bt.execute_read_file({"path": path})
            # 外部工具把行尾转成 CRLF（内容不变）：旧指纹仍应通过校验
            self._write(path, b"TARGET\r\ntail\r\n")
            result = bt.execute_edit_file({
                "path": path, "old_string": "TARGET", "new_string": "DONE",
                "expected_hash": first["content_hash"],
            })
            self.assertTrue(result["success"])
            with open(path, "rb") as handle:
                self.assertEqual(handle.read(), b"DONE\r\ntail\r\n")

    def test_write_file_expected_hash_survives_eol_only_change(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write(f"{tmp}/o.txt", b"one\ntwo\n")
            first = bt.execute_read_file({"path": path})
            self._write(path, b"one\r\ntwo\r\n")
            result = bt.execute_write_file({
                "path": path, "content": "new\n", "mode": "overwrite",
                "expected_hash": first["content_hash"],
            })
            self.assertTrue(result["success"])

    def test_edit_file_eol_style_unchanged(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write(f"{tmp}/s.txt", b"TARGET\r\ntail\r\n")
            result = bt.execute_edit_file({"path": path, "old_string": "TARGET", "new_string": "DONE"})
            self.assertEqual(result["eol_style"], "CRLF")
            # 无换行文件沿用旧口径报 LF
            path2 = self._write(f"{tmp}/s2.txt", b"TARGET")
            result2 = bt.execute_edit_file({"path": path2, "old_string": "TARGET", "new_string": "DONE"})
            self.assertEqual(result2["eol_style"], "LF")


if __name__ == "__main__":
    unittest.main()
