"""网页工具正确性回归；响应固定，不依赖搜索引擎实时内容。"""
import io
import threading
from http.client import IncompleteRead
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import unittest
from email.message import Message
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from mcp_server import web_tools_server as s


def fetch(raw, mode='text', **kwargs):
    with patch.object(s, '_http_request', return_value=('https://test.example/', 200, 'text/html; charset=utf-8', raw.encode())):
        return s._fetch_url_impl('https://test.example/', mode, kwargs.get('pattern', ''), kwargs.get('tag', ''), kwargs.get('max_chars', 8000), 5, '', 'GET', '', None, kwargs.get('offset', 0))


class FetchTests(unittest.TestCase):
    def test_selector_union_in_source_order_without_overlapping_duplicates(self):
        html = '<h2>标题</h2><div id=main><p>内部正文</p></div><p>末尾正文</p>'
        result = fetch(html, 'tag', tag='p, h2, div#main, p')
        self.assertTrue(result.endswith('标题\n----\n内部正文\n----\n末尾正文'))
        self.assertEqual(result.count('内部正文'), 1)

    def test_selector_union_rejects_empty_or_complex_selector(self):
        for tag in ('p,', 'p, div > span', ',p', ','.join(['p'] * 21)):
            with self.assertRaises(ValueError):
                s._extract_tag_blocks('<p>正文</p>', tag)

    def test_real_nested_element_not_script_string(self):
        html = '<script>"<div id=main>假内容</div>"</script><div id=main class="one two">前<div>嵌套</div>后<script>假正文</script><style>假样式</style></div>'
        result = fetch(html, 'tag', tag='div#main.two')
        self.assertIn('嵌套', result)
        self.assertIn('后', result)
        self.assertNotIn('假内容', result)
        self.assertNotIn('假正文', result)
        self.assertNotIn('假样式', result)

    def test_attribute_case_quotes_and_multiple_elements(self):
        blocks = s._extract_tag_blocks("<DIV CLASS='a b'>一</DIV><div class=b>二</div>", 'div.b')
        self.assertEqual(blocks, ['一', '二'])

    def test_missing_closing_tag_keeps_remaining_body(self):
        self.assertEqual(s._extract_tag_blocks('<div id=main>完整正文', 'div#main'), ['完整正文'])

    def test_empty_head_is_not_selector_failure(self):
        result = fetch('<html><head></head><body><h1>正文</h1></body></html>', 'tag', tag='head')
        self.assertIn('内容为空', result)
        self.assertNotIn('正文\n', result)

    def test_regex_intentionally_reads_original_script(self):
        result = fetch('<script>const value=42;</script>', 'regex', pattern=r'value=(\d+)')
        self.assertTrue(result.endswith('42'))

    def test_regex_truncation_is_explicit(self):
        self.assertIn('正则结果已截断', fetch('x' * 3000, 'regex', pattern='(.+)', max_chars=800))

    def test_used_and_declared_encoding_are_reported(self):
        self.assertIn('实际编码: utf-8', fetch('<p>中文正文</p>'))
        self.assertIn('声明/推断编码: utf-8', fetch('<p>中文正文</p>'))

    def test_fetch_pagination_uses_extracted_text_offsets(self):
        raw = '<main>' + '0123456789' * 40 + '</main>'
        first = fetch(raw, max_chars=200)
        second = fetch(raw, max_chars=200, offset=200)
        self.assertIn('next_offset=200', first)
        self.assertIn('本次字符 [200, 400)', second)
        self.assertTrue(first.endswith('0123456789' * 20))
        self.assertTrue(second.endswith('0123456789' * 20))
        self.assertNotIn('next_offset=', second)

    def test_empty_dynamic_page_explains_static_extraction_limit(self):
        result = fetch('<html><body><script>renderPage()</script></body></html>')
        self.assertIn('没有提取到静态正文', result)
        self.assertIn('JavaScript', result)

    def test_incomplete_transfer_retains_partial_body_and_marks_it(self):
        class Response:
            status = 200
            headers = {'Content-Type': 'text/html; charset=utf-8'}
            def geturl(self): return 'https://test.example/'
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def read(self, size): raise IncompleteRead('<main>已收到正文</main>'.encode(), 100)
        with patch.object(s, 'urlopen', return_value=Response()):
            result = s._fetch_url_impl('https://test.example/', 'text', '', '', 8000, 5, '', 'GET', '', None)
        self.assertIn('已收到正文', result)
        self.assertIn('部分响应', result)
        self.assertIn('IncompleteRead', result)

    def test_short_content_length_is_not_presented_as_complete(self):
        raw = b'<p>partial</p>'
        class Response(io.BytesIO):
            status = 200
            headers = {'Content-Type': 'text/html', 'Content-Length': '100'}
            def geturl(self): return 'https://test.example/'
        with patch.object(s, 'urlopen', return_value=Response(raw)):
            result = s._http_request('https://test.example/', allow_partial=True)
        self.assertEqual(result[3], raw)
        self.assertIn('Content-Length', result.partial_note)
        with patch.object(s, 'urlopen', return_value=Response(raw)):
            with self.assertRaisesRegex(ValueError, '未完整接收'):
                s._http_request('https://test.example/')

    def test_http_error_retains_status_headers_and_body(self):
        headers = Message(); headers['Content-Type'] = 'text/html; charset=utf-8'; headers['Retry-After'] = '30'
        error = HTTPError('https://test.example/', 429, 'Too Many Requests', headers, io.BytesIO('<p>请稍后</p>'.encode()))
        with patch.object(s, 'urlopen', side_effect=error):
            result = s._fetch_url_impl('https://test.example/', 'text', '', '', 8000, 5, '', 'GET', '', None)
        self.assertIn('HTTP 429', result); self.assertIn('Retry-After: 30', result); self.assertIn('请稍后', result)

    def test_http_error_body_remains_bounded(self):
        error = HTTPError('https://test.example/', 404, 'Not Found', {}, io.BytesIO(b'x' * 65))
        with patch.object(s, '_HTTP_MAX_TRANSFER_BYTES', 64), patch.object(s, 'urlopen', side_effect=error):
            with self.assertRaisesRegex(ValueError, '下载上限'):
                s._http_request('https://test.example/')

    def test_network_errors_are_classified(self):
        import socket, ssl
        from urllib.error import URLError
        cases = [
            (URLError(socket.gaierror(11001, 'getaddrinfo failed')), 'DNS 解析失败'),
            (URLError(socket.timeout('timed out')), '连接超时'),
            (URLError(ConnectionRefusedError(10061, 'refused')), '连接被拒绝'),
            (URLError(ConnectionResetError(10054, 'reset')), '连接被重置'),
        ]
        for err, label in cases:
            with patch.object(s, 'urlopen', side_effect=err):
                with self.assertRaisesRegex(ValueError, label):
                    s._http_request('https://test.example/')
        # SSL 失败且 DNS 同样不通时归因为 DNS（劫持冒充 TLS 的情况）
        ssl_err = URLError(ssl.SSLError('UNEXPECTED_EOF_WHILE_READING'))
        with patch.object(s, 'urlopen', side_effect=ssl_err), \
                patch.object(s, '_dns_resolves', return_value=False):
            with self.assertRaisesRegex(ValueError, 'DNS 解析失败'):
                s._http_request('https://test.example/')
        with patch.object(s, 'urlopen', side_effect=ssl_err), \
                patch.object(s, '_dns_resolves', return_value=True):
            with self.assertRaisesRegex(ValueError, 'TLS 握手失败'):
                s._http_request('https://tls-fake-host-xyz123.com/')


    def test_real_local_http_request_and_error_response(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                status = 429 if self.path == '/error' else 200
                body = '<div id=main>开始<div>内部</div>完整结尾</div>'.encode()
                self.send_response(status)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                if status == 429:
                    self.send_header('Retry-After', '60')
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f'http://127.0.0.1:{server.server_port}'
            text = s._fetch_url_impl(url, 'tag', '', 'div#main', 8000, 5, '', 'GET', '', None)
            self.assertIn('完整结尾', text)
            error = s._fetch_url_impl(url+'/error', 'text', '', '', 8000, 5, '', 'GET', '', None)
            self.assertIn('HTTP 429', error)
            self.assertIn('Retry-After: 60', error)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


class SearchTests(unittest.TestCase):
    def setUp(self):
        # 熔断器是模块全局状态：每个用例前后复位，避免顺序/跨文件依赖
        s._DDG_BREAKER_FAILS = 0
        s._DDG_BREAKER_SKIP_UNTIL = 0.0
        s._DDG_NET_FAILS = 0
        s._DDG_NET_SKIP_UNTIL = 0.0

    def tearDown(self):
        s._DDG_BREAKER_FAILS = 0
        s._DDG_BREAKER_SKIP_UNTIL = 0.0
        s._DDG_NET_FAILS = 0
        s._DDG_NET_SKIP_UNTIL = 0.0

    def test_ddg_net_skip_after_total_failure(self):
        # 网络层不可达：第一次返回聚合失败并挂起 NET 跳过，第二次直接跳过零请求
        with patch.object(s, '_http_request', side_effect=OSError('boom')) as http:
            with self.assertRaisesRegex(ValueError, '均失败'):
                s._fetch_ddg_results('python', 20)
            with self.assertRaisesRegex(ValueError, '已临时跳过'):
                s._fetch_ddg_results('python', 20)
        # 两次调用只产生第一次的 2 端点请求，第二次零请求
        self.assertEqual(http.call_count, 2)
        self.assertEqual(s._DDG_NET_FAILS, 1)

    def test_ddg_breaker_skips_after_consecutive_failures(self):
        # 页面拿到但解析失败（非网络层）：不走 NET 跳过，连续两次后走熔断跳过
        bad_page = ('', 200, 'text/html', b'<html><body>nothing useful</body></html>')
        with patch.object(s, '_http_request', return_value=bad_page) as http:
            for _ in range(2):
                with self.assertRaisesRegex(ValueError, '均失败'):
                    s._fetch_ddg_results('python', 20)
            # 第 3 次直接熔断，不再发请求
            with self.assertRaisesRegex(ValueError, '熔断跳过'):
                s._fetch_ddg_results('python', 20)
        # 2 次 × 2 端点 = 4 次请求，第 3 次零请求
        self.assertEqual(http.call_count, 4)

    def test_ddg_breaker_resets_on_success(self):
        html = '<a href="https://example.org" class="result__a">Python</a>'
        with patch.object(s, '_http_request', side_effect=OSError('boom')):
            for _ in range(2):
                with self.assertRaises(ValueError):
                    s._fetch_ddg_results('python', 20)
        # 冷却过期后成功一次：两套计数同时复位
        s._DDG_NET_SKIP_UNTIL = 0.0
        s._DDG_BREAKER_SKIP_UNTIL = 0.0
        with patch.object(s, '_http_request', return_value=('', 200, 'text/html', html.encode())):
            s._fetch_ddg_results('python', 20)
        self.assertEqual(s._DDG_BREAKER_FAILS, 0)
        self.assertEqual(s._DDG_NET_FAILS, 0)

    def test_ddg_attribute_order_classes_and_redirect_decoding(self):
        html = '<a href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.org%2F%3Fq%3Da%2526b&amp;rut=x" class="other result__a"><b>Python</b> 文档</a><a href="https://example.org" class="result__snippet extra">Python 示例</a>'
        with patch.object(s, '_http_request', return_value=('', 200, 'text/html', html.encode())):
            items, fallback = s._fetch_ddg_results('python', 20)
        self.assertEqual(items, [('Python 文档', 'https://example.org/?q=a%26b', 'Python 示例')])
        self.assertFalse(fallback)

    def test_ddg_lite_fallback_parses_title_and_snippet(self):
        html = '<a class="result-link other" href="https://docs.python.org/3.13/whatsnew/3.13.html">Python 3.13</a><td class="result-snippet">新特性 <b>说明</b></td>'
        with patch.object(s, '_http_request', side_effect=[
            ('', 202, 'text/html', b'challenge'), ('', 200, 'text/html', html.encode())
        ]) as http:
            items, fallback = s._fetch_ddg_results('Python 3.13 新特性', 20)
        self.assertEqual(items[0][2], '新特性 说明')
        self.assertFalse(fallback)
        self.assertEqual(http.call_count, 2)
        self.assertIn('lite.duckduckgo.com', http.call_args.args[0])

    def test_version_and_year_are_exact_ranking_priorities(self):
        pool = [('Python Python docs download', 'https://python.org/docs/', 'Python download'),
                ('Python 3.130', 'https://example.org/3.130', '2026'),
                ('Release notes', 'https://example.org/3.13/', '2026 changes')]
        ranked = s._relevance_rank(pool, 'Python 3.13 2026 新特性', 3)
        self.assertEqual(ranked[0], pool[2])
        self.assertFalse(s._entity_in_text('3.13', '3.130'))
        self.assertFalse(s._entity_in_text('2026', '12026'))

    def test_missing_version_warns_instead_of_claiming_precise_results(self):
        pool = [('Python', 'https://python.org/', 'Python general information')]
        with patch.object(s, '_fetch_bing_results', return_value=(pool, False)), patch.object(s, '_fetch_ddg_results', side_effect=ValueError('验证码')), \
                patch.object(s, '_fetch_sogou_results', return_value=([], False)), patch.object(s, '_fetch_so360_results', return_value=([], False)):
            result = s._web_search_impl('Python 3.13 features', 5)
        self.assertIn('结果未完整匹配', result)
        self.assertIn('DuckDuckGo', result)

    def test_full_bing_pool_does_not_exclude_specific_ddg_result(self):
        pool = [('Python', f'https://example.org/{i}', 'general') for i in range(s._WEB_SEARCH_MAX_RESULTS * 3)]
        precise = ('Python 3.13 新特性', 'https://docs.python.org/3.13/whatsnew/3.13.html', '介绍')
        with patch.object(s, '_fetch_bing_results', return_value=(pool, False)), patch.object(s, '_fetch_ddg_results', return_value=([precise], False)), \
                patch.object(s, '_fetch_sogou_results', return_value=([], False)), patch.object(s, '_fetch_so360_results', return_value=([], False)):
            result = s._web_search_impl('Python 3.13 whatsnew', 1)
        self.assertIn(precise[1], result)
        self.assertNotIn('https://example.org/0', result)

    def test_challenge_is_failure_not_zero_results(self):
        with patch.object(s, '_http_request', return_value=('', 202, 'text/html', b'<h1>Verify you are human</h1>')):
            with self.assertRaisesRegex(ValueError, '验证码'):
                s._fetch_ddg_results('python', 20)

    def test_recognized_no_results_is_empty(self):
        with patch.object(s, '_http_request', return_value=('', 200, 'text/html', b'<div class="no-results">No results</div>')):
            self.assertEqual(s._fetch_ddg_results('nonsense', 20), ([], False))

    def test_query_sent_without_rewriting(self):
        seen = []
        def response(url, **kwargs):
            seen.append(url); return ('', 200, 'text/html', b'<div class="no-results">No results</div>')
        with patch.object(s, '_http_request', side_effect=response):
            s._fetch_bing_results('beautifulsoup4 site:github.com', 20)
            s._fetch_ddg_results('beautifulsoup4 site:github.com', 20)
        self.assertTrue(all(parse_qs(urlsplit(url).query)['q'] == ['beautifulsoup4 site:github.com'] for url in seen))

    def test_site_constraint_excludes_wrong_host(self):
        pool = [('Python', 'https://github.com/python/a', ''), ('Python', 'https://github.com.evil.test/python', ''), ('Python', 'https://other.test', '')]
        with patch.object(s, '_fetch_bing_results', return_value=(pool, False)):
            result = s._web_search_impl('python site:github.com', 8, 'bing')
        self.assertIn('https://github.com/python/a', result)
        self.assertNotIn('evil.test', result); self.assertNotIn('other.test', result)

    def test_unrelated_english_pool_triggers_fallback_and_is_discarded(self):
        pool = [('Falkland Islands', 'https://example.org/islands', '旅游')]
        with patch.object(s, '_fetch_bing_results', return_value=(pool, False)), patch.object(s, '_fetch_ddg_results', side_effect=ValueError('验证码')) as ddg, \
                patch.object(s, '_fetch_sogou_results', return_value=([], False)), patch.object(s, '_fetch_so360_results', return_value=([], False)):
            result = s._web_search_impl('beautifulsoup4', 8)
        ddg.assert_called_once(); self.assertIn('未获得可靠结果', result); self.assertNotIn('Falkland Islands', result)

    def test_max_results_only_changes_display_count(self):
        pool = [('Python '+str(i), 'https://python.org/'+str(i), '') for i in range(20)]
        with patch.object(s, '_fetch_bing_results', return_value=(pool, False)) as bing, patch.object(s, '_fetch_ddg_results') as ddg:
            small = s._web_search_impl('python', 3)
            large = s._web_search_impl('python', 20)
        self.assertEqual(bing.call_args_list[0], bing.call_args_list[1]); ddg.assert_not_called()
        self.assertIn('共 3 条', small); self.assertIn('共 20 条', large)

    def test_explicit_ddg_error_does_not_claim_bing_failed(self):
        # 显式引擎失败不再抛错：返回 0 条 + 健康摘要 + status=blocked，不牵连 Bing
        with patch.object(s, '_fetch_ddg_results', side_effect=ValueError('验证码')):
            result = s._web_search_impl('python', 8, 'ddg')
        self.assertIn('共 0 条', result)
        self.assertIn('DuckDuckGo=blocked', result)
        self.assertIn('status=blocked', result)
        self.assertNotIn('Bing=', result)


if __name__ == '__main__':
    unittest.main()
