"""MCP 网页工具的下载与解压资源上限。"""
import gzip
import io
import unittest
from unittest.mock import patch

from mcp_server import web_tools_server as server


class HttpLimitTests(unittest.TestCase):
    def test_large_http_body_is_rejected_before_full_read(self):
        class Response(io.BytesIO):
            headers = {}
            status = 200

            def geturl(self):
                return "https://example.test/"

        with patch.object(server, "_HTTP_MAX_TRANSFER_BYTES", 64):
            with patch.object(server, "urlopen", return_value=Response(b"x" * 65)):
                with self.assertRaisesRegex(ValueError, "下载上限"):
                    server._http_request("https://example.test/")

    def test_compressed_body_expansion_is_bounded(self):
        payload = gzip.compress(b"x" * 65)
        with patch.object(server, "_HTTP_MAX_DECOMPRESSED_BYTES", 64):
            with self.assertRaisesRegex(ValueError, "解压后"):
                server._decompress_http_body(payload, 16 + server.zlib.MAX_WBITS)

    def test_head_ignores_content_length_mismatch(self):
        # HEAD 按协议无 body：带 Content-Length 也不得误判为部分响应
        class Response(io.BytesIO):
            headers = {"Content-Length": "1256"}
            status = 200

            def geturl(self):
                return "https://example.test/"

        with patch.object(server, "urlopen", return_value=Response(b"")):
            result = server._http_request("https://example.test/", method="HEAD", allow_partial=True)
        self.assertEqual(result.partial_note, "")

    def test_get_short_body_still_flagged_partial(self):
        # GET 短于 Content-Length 仍是真部分响应（与 HEAD 豁免对照）
        class Response(io.BytesIO):
            headers = {"Content-Length": "1256"}
            status = 200

            def geturl(self):
                return "https://example.test/"

        with patch.object(server, "urlopen", return_value=Response(b"short")):
            result = server._http_request("https://example.test/", method="GET", allow_partial=True)
        self.assertIn("Content-Length", result.partial_note)

    def test_socket_timeout_has_tag_and_next_action(self):
        with patch.object(server, "urlopen", side_effect=TimeoutError("timed out")):
            with self.assertRaisesRegex(ValueError, r"\[timeout\] 请求超时.+next_action="):
                server._http_request("https://example.test/")


if __name__ == "__main__":
    unittest.main()
