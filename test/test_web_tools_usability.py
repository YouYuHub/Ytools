"""网络工具易用性回归（实测报告 Top 问题）：token 匹配、引擎降级、错误分类、回显。"""
import socket
import ssl
import unittest
from unittest.mock import patch
from urllib.error import URLError

from mcp_server import web_tools_server as s


def _resp(html, url="https://test.example/page", status=200, content_type="text/html; charset=utf-8"):
    body = html.encode() if isinstance(html, str) else html
    return (url, status, content_type, body)


PAGE = ("<html><head><title>Demo</title></head><body><main>"
        "<h1>主标题</h1><p>第一段</p><p>第二段</p>"
        "<p><a href=\"/next\">下一页</a></p></main></body></html>")


class TokenMatchTests(unittest.TestCase):
    def test_camelcase_split_matches_spaced_title(self):
        item = ("Task Group tutorial", "https://realpython.com/asyncio-task-group/", "learn task group")
        self.assertEqual(s._relevance_grade(item, "asyncio TaskGroup"), 2)

    def test_hyphen_form_matches(self):
        item = ("task-group example", "https://blog.test/task-group", "asyncio task-group")
        self.assertEqual(s._relevance_grade(item, "asyncio TaskGroup"), 2)

    def test_dotted_form_matches(self):
        item = ("asyncio.TaskGroup", "https://docs.python.org/3/library/asyncio-task.html", "TaskGroup")
        self.assertEqual(s._relevance_grade(item, "asyncio TaskGroup"), 2)

    def test_partial_subtokens_do_not_count_as_hit(self):
        # 只含 group 不含 task：taskgroup 一词不算命中，整条最多弱相关
        item = ("group chat apps", "https://chat.test/groups", "best group chat")
        self.assertEqual(s._relevance_grade(item, "asyncio TaskGroup"), 0)

    def test_version_tokens_are_not_split(self):
        self.assertEqual(s._split_en_token("3.13"), set())
        self.assertEqual(s._split_en_token("2026"), set())
        self.assertEqual(s._split_en_token("TaskGroup"), {"task", "group"})

    def test_unrelated_still_zero(self):
        item = ("Falkland Islands", "https://example.org/islands", "旅游")
        self.assertEqual(s._relevance_grade(item, "asyncio TaskGroup"), 0)
        self.assertEqual(s._relevance_grade(item, "beautifulsoup4"), 0)

    def test_doc_host_title_boost(self):
        doc = ("asyncio", "https://docs.python.org/3/library/asyncio.html", "index")
        blog = ("asyncio", "https://randomblog.test/a", "index")
        self.assertEqual(s._relevance_grade(doc, "asyncio TaskGroup"), 2)
        self.assertEqual(s._relevance_grade(blog, "asyncio TaskGroup"), 1)


class EngineDegradeTests(unittest.TestCase):
    def test_explicit_sogou_failure_is_graceful(self):
        with patch.object(s, "_fetch_sogou_results", side_effect=ValueError("搜狗反爬拦截（antispider）")):
            result = s._web_search_impl("python 教程", 5, "sogou")
        self.assertIn("共 0 条", result)
        self.assertIn("搜狗=blocked", result)
        self.assertIn("status=blocked", result)
        self.assertIn("未获得可靠结果", result)

    def test_explicit_bing_empty_is_no_match(self):
        with patch.object(s, "_fetch_bing_results", return_value=([], False)):
            result = s._web_search_impl("asdfghjklqwerty", 5, "bing")
        self.assertIn("共 0 条", result)
        self.assertIn("status=no_match", result)

    def test_auto_all_fail_is_graceful_with_health(self):
        with patch.object(s, "_fetch_bing_results", side_effect=ValueError("Bing HTTP 500")), \
                patch.object(s, "_fetch_sogou_results", side_effect=ValueError("搜狗反爬拦截")), \
                patch.object(s, "_fetch_ddg_results", side_effect=ValueError("验证码")), \
                patch.object(s, "_fetch_so360_results", return_value=([], False)):
            result = s._web_search_impl("python", 5)
        self.assertIn("共 0 条", result)
        self.assertIn("[web_search] 引擎:", result)
        self.assertIn("Bing=network_error", result)
        self.assertIn("status=blocked", result)  # blocked 优先于 network_error/no_match

    def test_health_line_in_normal_result(self):
        pool = [("Python", "https://python.org/", "Python")]
        with patch.object(s, "_fetch_bing_results", return_value=(pool, False)), \
                patch.object(s, "_fetch_sogou_results", return_value=([], False)), \
                patch.object(s, "_fetch_ddg_results", return_value=([], False)):
            result = s._web_search_impl("python", 5)
        self.assertIn("[web_search] 引擎:", result)
        self.assertIn("Bing=ok(1条)", result)

    def test_classify_engine_failure(self):
        self.assertEqual(s._classify_engine_failure("搜狗反爬拦截（antispider）"), "blocked")
        self.assertEqual(s._classify_engine_failure("360 搜索触发反爬验证（qcaptcha）"), "blocked")
        self.assertEqual(s._classify_engine_failure("DuckDuckGo HTML/Lite 均失败：boom"), "network_error")
        self.assertEqual(s._classify_engine_failure("Bing HTTP 500"), "network_error")
        self.assertEqual(s._classify_engine_failure("Bing 未解析到结果xxx"), "parse_error")
        self.assertEqual(s._classify_engine_failure("something else"), "no_match")

    def test_360_captcha_vs_noresult_split(self):
        captcha_page = ("https://qcaptcha.so.com/captcha?src=so", 200, "text/html",
                        "<html>请输入验证码 captcha</html>".encode())
        with patch.object(s, "_http_request", return_value=captcha_page):
            with self.assertRaisesRegex(ValueError, "反爬验证"):
                s._fetch_so360_results("x", 5)
        noresult_page = ("https://www.so.com/noresult?q=x", 200, "text/html",
                         "<html>抱歉，没有找到相关结果</html>".encode())
        with patch.object(s, "_http_request", return_value=noresult_page):
            self.assertEqual(s._fetch_so360_results("x", 5), ([], False))

    def test_site_filter_reports_counts(self):
        pool = [("Python", "https://github.com/python/a", ""), ("Python", "https://other.test", "")]
        with patch.object(s, "_fetch_bing_results", return_value=(pool, False)):
            result = s._web_search_impl("python site:github.com", 8, "bing")
        self.assertIn("site: 过滤保留 1/2 条", result)


SPAM_BING = ('<ol id="b_results"><li class="b_algo">'
             '<h2><a href="http://www.pizzamarzano.cn/2019jccxknxl.aspx">www.pizzamarzano.cn</a></h2>'
             "</li></ol>")
GOOD_BING = ('<ol id="b_results">'
             '<li class="b_algo"><h2><a href="https://docs.python.org/3/library/asyncio.html">asyncio docs</a></h2>'
             '<div class="b_caption"><p>asyncio TaskGroup guide</p></div></li>'
             '<li class="b_algo"><h2><a href="https://realpython.com/async-io-python/">asyncio walkthrough</a></h2>'
             '<div class="b_caption"><p>Task Group tutorial</p></div></li></ol>')


class BingDegradedTests(unittest.TestCase):
    def test_pool_all_unrelated(self):
        spam = [("www.pizzamarzano.cn", "http://www.pizzamarzano.cn/x", "www.pizzamarzano.cn")]
        self.assertTrue(s._pool_all_unrelated(spam, "asyncio TaskGroup"))
        good = [("asyncio docs", "https://docs.python.org/3/library/asyncio.html", "TaskGroup")]
        self.assertFalse(s._pool_all_unrelated(good, "asyncio TaskGroup"))
        self.assertFalse(s._pool_all_unrelated([], "asyncio TaskGroup"))

    def test_degraded_page_retries_with_en_us(self):
        seen = []

        def response(url, **kwargs):
            seen.append(url)
            html = SPAM_BING if len(seen) == 1 else GOOD_BING
            return ("", 200, "text/html", html.encode())

        with patch.object(s, "_http_request", side_effect=response), patch("time.sleep"):
            pool, fallback = s._fetch_bing_results("asyncio TaskGroup", 5)
        self.assertEqual(len(seen), 2)
        self.assertIn("mkt=en-US", seen[1])
        self.assertFalse(fallback)
        self.assertTrue(any("docs.python.org" in item[1] for item in pool))

    def test_persistent_degraded_raises(self):
        with patch.object(s, "_http_request",
                          return_value=("", 200, "text/html", SPAM_BING.encode())), patch("time.sleep"):
            with self.assertRaisesRegex(ValueError, "降级页"):
                s._fetch_bing_results("asyncio TaskGroup", 5)


class ErrorClassifyTests(unittest.TestCase):
    def test_codes_keep_legacy_substrings(self):
        dns = s._classify_url_error(URLError(socket.gaierror(11001, "getaddrinfo failed")), "https://x.test/")
        self.assertIn("[dns]", dns)
        self.assertIn("DNS 解析失败", dns)
        timeout = s._classify_url_error(URLError(socket.timeout("timed out")), "https://x.test/")
        self.assertIn("[timeout]", timeout)
        self.assertIn("next_action=", timeout)
        refused = s._classify_url_error(URLError(ConnectionRefusedError(10061, "refused")), "https://x.test/")
        self.assertIn("[connection]", refused)

    def test_dns_string_fallback(self):
        err = s._classify_url_error(URLError(OSError("Name or service not known")), "https://x.test/")
        self.assertIn("[dns]", err)

    def test_reserved_fake_host_is_dns(self):
        with patch.object(s, "_dns_resolves", return_value=True):  # 即使劫持网络返回假 IP
            msg = s._classify_url_error(
                URLError(ssl.SSLError("UNEXPECTED_EOF")), "https://no-such-domain-xyz-12345.invalid/")
        self.assertIn("[dns]", msg)
        self.assertIn("保留测试域名", msg)

    def test_tls_hint_mentions_dns_hijack(self):
        with patch.object(s, "_dns_resolves", return_value=True):
            msg = s._classify_url_error(URLError(ssl.SSLError("UNEXPECTED_EOF")), "https://tls-fake-host-xyz123.com/")
        self.assertIn("[tls]", msg)
        self.assertIn("核验 DNS", msg)

    def test_http_status_notes(self):
        with patch.object(s, "_http_request", return_value=_resp("<html></html>", status=403)):
            result = s._fetch_url_impl("https://x.test/", "text", "", "", 8000, 5, "", "GET", "", None)
        self.assertIn("[blocked] HTTP 403", result)
        with patch.object(s, "_http_request", return_value=_resp("<html></html>", status=404)):
            result = s._fetch_url_impl("https://x.test/", "text", "", "", 8000, 5, "", "GET", "", None)
        self.assertIn("HTTP 404", result)


class LoginWallTests(unittest.TestCase):
    def test_detect_login_wall(self):
        warning = s._detect_login_wall("https://www.zhihu.com/", "https://www.zhihu.com/signin?next=%2F")
        self.assertIn("warning=login_wall", warning)
        self.assertEqual(s._detect_login_wall("https://a.test/", "https://a.test/"), "")

    def test_login_wall_in_fetch_notes(self):
        html = "<html><head><title>登录 - 知乎</title></head><body>登录框</body></html>"
        resp = _resp(html, url="https://www.zhihu.com/signin?next=%2F")
        with patch.object(s, "_http_request", return_value=resp):
            result = s._fetch_url_impl("https://www.zhihu.com/", "text", "", "", 8000, 5, "", "GET", "", None)
        self.assertIn("login_wall", result)

    def test_redirect_note(self):
        self.assertEqual(s._redirect_note("http://a.test", "https://a.test/"), "")
        self.assertIn("已重定向", s._redirect_note("https://a.test/", "https://b.test/other"))


class ModeEchoTests(unittest.TestCase):
    def test_fetch_tag_echo(self):
        with patch.object(s, "_http_request", return_value=_resp(PAGE)):
            result = s._fetch_url_impl("https://x.test/", "tag", "", "h1", 8000, 5, "", "GET", "", None)
        self.assertIn("mode=tag", result)
        self.assertIn('tag="h1" 命中 1 块', result)

    def test_fetch_tag_multi_selector_counts(self):
        with patch.object(s, "_http_request", return_value=_resp(PAGE)):
            result = s._fetch_url_impl("https://x.test/", "tag", "", "h1,p", 8000, 5, "", "GET", "", None)
        self.assertIn("命中", result)
        self.assertIn("h1:1", result)
        self.assertIn("p:3", result)

    def test_fetch_html_and_regex_echo(self):
        with patch.object(s, "_http_request", return_value=_resp(PAGE)):
            html_result = s._fetch_url_impl("https://x.test/", "html", "", "", 8000, 5, "", "GET", "", None)
            regex_result = s._fetch_url_impl("https://x.test/", "regex", "主标题", "", 8000, 5, "", "GET", "", None)
        self.assertIn("mode=html", html_result)
        self.assertIn("原始 HTML", html_result)
        self.assertIn("mode=regex", regex_result)
        self.assertIn('pattern="主标题" 命中 1 条', regex_result)


class BlockedPageTests(unittest.TestCase):
    def test_cf_page_is_blocked_not_browser_hint(self):
        html = "<html><head><title>Just a moment...</title></head><body>challenge-platform</body></html>"
        with patch.object(s, "_http_request", return_value=_resp(html, status=403)):
            result = s._fetch_url_impl("https://x.test/", "text", "", "", 8000, 5, "", "GET", "", None)
        self.assertIn("[blocked]", result)
        self.assertNotIn("browser_navigate", result)

    def test_js_hint_has_no_browser_tools(self):
        html = '<html><body><div id="react-root"></div></body></html>'
        with patch.object(s, "_http_request", return_value=_resp(html)):
            result = s._fetch_url_impl("https://x.test/", "text", "", "", 8000, 5, "", "GET", "", None)
        self.assertNotIn("browser_navigate", result)
        self.assertIn("mode=html/tag", result)


class WebOpenModeTests(unittest.TestCase):
    def test_tag_mode_keeps_links(self):
        with patch.object(s, "_http_request", return_value=_resp(PAGE)):
            result = s._web_open_impl("https://test.example/article", mode="tag", tag="h1")
        self.assertIn("mode=tag", result)
        self.assertIn("主标题", result)
        self.assertNotIn("第一段", result)
        self.assertIn("可跟进链接", result)

    def test_regex_mode(self):
        with patch.object(s, "_http_request", return_value=_resp(PAGE, url="https://test.example/article")):
            result = s._web_open_impl("https://test.example/article", mode="regex", pattern="第一段|第二段")
        self.assertIn("mode=regex", result)
        self.assertIn("命中 2 条", result)

    def test_mode_validation_fails_fast(self):
        with self.assertRaisesRegex(ValueError, "mode 仅支持"):
            s._web_open_impl("https://test.example/", mode="json")
        with self.assertRaisesRegex(ValueError, "必须提供 tag 参数"):
            s._web_open_impl("https://test.example/", mode="tag")
        with self.assertRaisesRegex(ValueError, "必须提供 pattern 参数"):
            s._web_open_impl("https://test.example/", mode="regex")


class BinarySplitTests(unittest.TestCase):
    def test_fetch_binary(self):
        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 100
        with patch.object(s, "_http_request", return_value=_resp(png, content_type="image/png")):
            result = s._fetch_url_impl("https://x.test/a.png", "text", "", "", 8000, 5, "", "GET", "", None)
        self.assertIn("二进制内容不支持文本提取", result)
        self.assertIn("108 字节", result)
        self.assertIn("next_action=", result)

    def test_web_open_binary(self):
        data = b"PK\x03\x04" + b"\x00" * 50
        with patch.object(s, "_http_request", return_value=_resp(data, content_type="application/zip")):
            result = s._web_open_impl("https://x.test/a.zip")
        self.assertIn("二进制内容", result)

    def test_json_is_not_binary(self):
        self.assertFalse(s._is_binary_response("application/json"))
        self.assertFalse(s._is_binary_response("text/html; charset=utf-8"))
        self.assertTrue(s._is_binary_response("video/mp4"))


class HeadersModeTests(unittest.TestCase):
    def _head_resp(self):
        return s._HttpResult("https://x.test/", 200, "text/html", b"",
                             {"Content-Type": "text/html", "Content-Length": "1256"})

    def test_headers_mode_dumps_response_headers(self):
        with patch.object(s, "_http_request", return_value=self._head_resp()):
            result = s._fetch_url_impl("https://x.test/", "headers", "", "", 8000, 5, "", "HEAD", "", None)
        self.assertIn("mode=headers", result)
        self.assertIn("Content-Length: 1256", result)
        self.assertNotIn("部分响应", result)

    def test_head_text_mode_points_to_headers(self):
        with patch.object(s, "_http_request", return_value=self._head_resp()):
            result = s._fetch_url_impl("https://x.test/", "text", "", "", 8000, 5, "", "HEAD", "", None)
        self.assertNotIn("部分响应", result)
        self.assertIn("mode=headers", result)

    def test_web_open_rejects_headers_mode(self):
        # headers 只属于 fetch_url：open/click 是正文+链接口径，不跟进
        with self.assertRaisesRegex(ValueError, "mode 仅支持"):
            s._web_open_impl("https://test.example/", mode="headers")

    def test_tag_descendant_error_names_the_limitation(self):
        with patch.object(s, "_http_request", return_value=_resp(PAGE)):
            with self.assertRaisesRegex(ValueError, "后代选择器"):
                s._fetch_url_impl("https://x.test/", "tag", "", "div#content h1", 8000, 5, "", "GET", "", None)


class LongQueryHintTests(unittest.TestCase):
    def test_term_count_mixed_query(self):
        query = "Python 协程 asyncio TaskGroup 用法与 gather 的差别详解"
        self.assertGreaterEqual(s._query_term_count(query), 6)
        self.assertEqual(s._query_term_count("asyncio taskgroup"), 2)

    def test_hint_triggers_on_low_strong_ratio(self):
        query = "Python 协程 asyncio TaskGroup 用法与 gather 的差别详解"
        hint = s._long_query_hint(query, 2, 10)
        self.assertIn("2/10", hint)
        self.assertIn("精简", hint)

    def test_hint_silent_for_short_or_good_queries(self):
        self.assertEqual(s._long_query_hint("asyncio taskgroup", 0, 3), "")
        query = "Python 协程 asyncio TaskGroup 用法与 gather 的差别详解"
        self.assertEqual(s._long_query_hint(query, 8, 10), "")

    def test_hint_appears_in_search_output(self):
        query = "Python 协程 asyncio TaskGroup 用法与 gather 的差别详解"
        items = [("t%d" % i, "https://e%d.test/" % i, "s%d" % i) for i in range(10)]
        grades = [2, 2, 1, 1, 1, 1, 1, 1, 1, 1]

        def fake_grade(item, _q):
            return grades[items.index(item)]

        with patch.object(s, "_fetch_bing_results", return_value=(items, True)), \
                patch.object(s, "_relevance_grade", side_effect=fake_grade):
            result = s._web_search_impl(query, 8, "bing")
        self.assertIn("疑似搜索引擎拆词泛化", result)


if __name__ == "__main__":
    unittest.main()
