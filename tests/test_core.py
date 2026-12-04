"""zhihu-sync 核心逻辑单元测试（使用标准库 unittest，零第三方依赖）。"""
import io
import json
import os
import re
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path
from queue import Queue
from unittest import mock
from urllib.error import HTTPError, URLError

from zhihu_sync_cli import __version__, cli, config, content, indexer, lock, markdown, openapi, state


class TestCoreFixes(unittest.TestCase):
    def test_version_is_consistent(self):
        pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
        project = pyproject.read_text(encoding="utf-8").split("[project]", 1)[1].split("\n[", 1)[0]
        version = re.search(r'^version\s*=\s*"([^"]+)"', project, re.MULTILINE)
        self.assertIsNotNone(version)
        self.assertEqual(version.group(1), __version__)

    def test_fix_imgs_and_html_to_md_resolve_lazy_images(self):
        placeholder = "data:image/svg+xml;base64,PHN2Zy8+"
        cases = (
            ('data-original="https://example.test/original.png"', "original"),
            ("data-actualsrc='https://example.test/actual.png'", "actual"),
            ('data-src="https://example.test/src.png"', "src"),
            (
                'data-src="https://example.test/src.png" '
                "data-actualsrc='https://example.test/actual.png' "
                "data-original='https://example.test/original.png'",
                "original",
            ),
            (
                'data-src="https://example.test/src.png" '
                "data-actualsrc='https://example.test/actual.png'",
                "actual",
            ),
            (
                'data-srcset="https://example.test/wrong.png" data-original=" " '
                'data-actualsrc="" data-src="https://example.test/src.png"',
                "src",
            ),
        )
        for attrs, image in cases:
            with self.subTest(attrs=attrs):
                url = f"https://example.test/{image}.png"
                raw = f"""<img alt="示例 > 图片" src="{placeholder}" {attrs} src='{placeholder}' />"""
                self.assertEqual(markdown.fix_imgs(raw), f'<img src="{url}" alt="示例 > 图片" {attrs} />')
                md = markdown.html_to_md(raw)
                self.assertIn(url, md)
                self.assertNotIn(placeholder, md)
                with mock.patch.dict("sys.modules", {"html2text": None}):
                    self.assertEqual(markdown.html_to_md(raw), f"![示例 > 图片]({url})")

        unchanged = f'<img src="{placeholder}" data-srcset="https://example.test/wrong.png">'
        self.assertEqual(markdown.fix_imgs(unchanged), unchanged)
        self.assertEqual(
            markdown.fix_imgs("<img data-src='https://example.test/src.png'>"),
            '<img src="https://example.test/src.png" data-src=\'https://example.test/src.png\'>',
        )

    def test_yaml_roundtrip_and_escaping(self):
        """验证 YAML frontmatter 双引号/反斜杠转义、列表拆分与未知字段保留。"""
        meta = {
            "title": '如何评价 "WorkBuddy" \\ 测试?',
            "type": "回答",
            "type_en": "answer",
            "author": '张三, "AI"',
            "author_token": "zhangsan",
            "question": '问题："A\\B"',
            "question_id": "1234567890123456789",
            "fav_date": "2026-11-28",
            "url": "https://www.zhihu.com/answer/999",
            "content_id": "999",
            "collections": ["默认收藏夹", '专题, "A"'],
            "full_text": False,
            "custom_ext": "keep-me",
        }
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            p, _ = markdown.write_markdown_archive(
                target_dir=out_dir,
                stem="test-doc",
                meta=meta,
                body="正文内容",
                summary_only=True,
            )
            parsed = markdown.read_frontmatter_from_file(p)
            self.assertIsNotNone(parsed)
            self.assertEqual(parsed["title"], meta["title"])
            self.assertEqual(parsed["author"], meta["author"])
            self.assertEqual(parsed["question_id"], "1234567890123456789")
            self.assertEqual(parsed["collections"], ["默认收藏夹", '专题, "A"'])
            self.assertEqual(parsed["full_text"], False)
            self.assertEqual(parsed["custom_ext"], "keep-me")

    def test_fix_imgs_filters_lazy_image_schemes(self):
        for url in (
            "javascript:blocked", "VbScRiPt:blocked", "file:///tmp/image.png",
            "http:missing-slashes", "java&#x09;script&#58;blocked",
        ):
            with self.subTest(blocked=url):
                raw = f'<img src="placeholder.png" data-original="{url}">'
                self.assertEqual(markdown.fix_imgs(raw), raw)

        for url in (
            "https://example.test/image.png", "http://example.test/image.png",
            "data:image/png;base64,AAAA", "//example.test/image.png", "../img/image.png",
        ):
            with self.subTest(allowed=url):
                attrs = (
                    'data-original="javascript:blocked" data-actualsrc="vbscript:blocked" '
                    f'data-src="{url}"'
                )
                raw = f'<img src="placeholder.png" {attrs}>'
                self.assertEqual(markdown.fix_imgs(raw), f'<img src="{url}" {attrs}>')

    def test_cdp_recv_loop_survives_idle_timeouts(self):
        class WebSocketTimeoutException(Exception):
            pass

        frames = Queue()
        frames.put(TimeoutError())
        frames.put(WebSocketTimeoutException())

        def recv():
            frame = frames.get(timeout=3)
            if isinstance(frame, Exception):
                raise frame
            return frame

        ws = mock.Mock()
        ws.recv.side_effect = recv
        ws.close.side_effect = lambda: frames.put(TimeoutError())
        ws.send.side_effect = lambda msg: frames.put(json.dumps({
            "id": json.loads(msg)["id"], "result": {"ok": True},
        }))
        websocket = mock.Mock(WebSocketTimeoutException=WebSocketTimeoutException)
        websocket.create_connection.return_value = ws
        with mock.patch.dict("sys.modules", {"websocket": websocket}):
            client = content._CDPClient("ws://localhost/test")
        try:
            self.assertEqual(client.send("Test.first", timeout=2), {"id": 1, "result": {"ok": True}})
            self.assertEqual(client.send("Test.second", timeout=2), {"id": 2, "result": {"ok": True}})
            self.assertFalse(client._closed)
            ws.settimeout.assert_called_once_with(60)
        finally:
            client.close()

    def test_cdp_recv_error_interrupts_current_and_future_sends(self):
        ws = mock.Mock()
        ws.recv.side_effect = OSError("连接断开")
        websocket = mock.Mock(WebSocketTimeoutException=TimeoutError)
        websocket.create_connection.return_value = ws
        with mock.patch.dict("sys.modules", {"websocket": websocket}), \
             mock.patch.object(content.threading, "Thread"):
            client = content._CDPClient("ws://localhost/test")

        ws.send.side_effect = lambda msg: client._recv_loop()
        with mock.patch.object(content, "time") as clock:
            clock.monotonic.return_value = 0
            clock.sleep.side_effect = AssertionError("断线后不应等待")
            with self.assertRaisesRegex(ConnectionError, "CDP 连接已断开"):
                client.send("Test.first")
            self.assertTrue(client._closed)
            clock.reset_mock()
            with self.assertRaisesRegex(ConnectionError, "CDP 连接已断开"):
                client.send("Test.second")
            clock.monotonic.assert_not_called()
        ws.send.assert_called_once()
        self.assertEqual(client._pending, {})

    def test_cdp_send_error_marks_connection_closed(self):
        ws = mock.Mock()
        error = OSError("发送失败")
        ws.send.side_effect = error
        websocket = mock.Mock(WebSocketTimeoutException=TimeoutError)
        websocket.create_connection.return_value = ws
        with mock.patch.dict("sys.modules", {"websocket": websocket}), \
             mock.patch.object(content.threading, "Thread"):
            client = content._CDPClient("ws://localhost/test")

        with self.assertRaises(OSError) as raised:
            client.send("Test.first")
        self.assertIs(raised.exception, error)
        self.assertTrue(client._closed)
        self.assertEqual(client._pending, {})
        with self.assertRaises(ConnectionError):
            client.send("Test.second")
        ws.send.assert_called_once()

    def test_content_fetcher_cdp_breaker_counts_only_consecutive_failures(self):
        browser = mock.Mock()
        browser.fetch.side_effect = [None, None, {"content": "<p>正文</p>"}, None, None, None]
        fetcher = content.ContentFetcher(browser, cdp_fail_threshold=3)

        for cid in ("1", "2"):
            self.assertIsNone(fetcher.fetch("article", cid))
        result = fetcher.fetch("article", "3")
        self.assertEqual((result["_source"], result["body"]), ("cdp", "正文"))

        for cid in ("4", "5", "6", "7"):
            self.assertIsNone(fetcher.fetch("article", cid))
        self.assertEqual(browser.fetch.call_args_list, [
            mock.call("article", str(cid)) for cid in range(1, 7)
        ])

    def test_parse_immersion_url(self):
        u = "https://www.zhihu.com/video/immersion/feed/123456?object_type=pin&scene=test"
        self.assertEqual(markdown.parse_url(u), ("pin", "123456"))
        self.assertEqual(markdown.norm_key(u), "pin:123456")

    def test_max_truncation_does_not_lose_31st_item(self):
        """P0 回归测试：31 条新增按 --max 20 消费后，剩余 11 条留在队列，次日零新增可继续消费。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out_dir = root / "out"
            st_dir = root / "state"
            cfg = config.SyncConfig(
                output_dir=out_dir,
                state_dir=st_dir,
                browser_profile_dir=root / "prof",
                max_items_per_run=20,
                fetch_gap_seconds=0.0,
                enum_gap_seconds=0.0,
            )
            cfg.ensure_dirs()
            settings = root / "config.json"
            settings.write_text(json.dumps({"fetch_gap_seconds": 0, "enum_gap_seconds": 0}), encoding="utf-8")

            fake_items = [
                {
                    "Url": f"https://www.zhihu.com/answer/{1000 + i}",
                    "Title": f"测试问题 {i}",
                    "Author": {"Name": f"作者{i}"},
                    "FavTime": 1700000000 + i,
                    "ContentType": "answer",
                    "Summary": f"摘要 {i}",
                }
                for i in range(31)
            ]

            class FakeClient:
                def __init__(self, *a, **kw):
                    pass

                def list_favlists(self):
                    return [{"UrlToken": "fav1", "Title": "默认收藏夹", "IsPublic": True}]

                def fetch_favlist_contents(self, token, gap=0.6):
                    return fake_items, True

            with mock.patch.dict(os.environ, {"ZHIHU_ACCESS_SECRET": "dummy"}), \
                 mock.patch.object(cli, "ZhihuOpenClient", FakeClient):
                rc1 = cli.main([
                    "--config", str(settings),
                    "--output-dir", str(out_dir),
                    "--state-dir", str(st_dir),
                    "sync", "--max", "20", "--summary-only", "--json",
                ])
                self.assertEqual(rc1, 0)
                st1 = state.load_state(cfg.state_file)
                self.assertEqual(len(st1["known"]), 20)
                self.assertEqual(len(st1["pending"]), 11)

                # 次日零新增：--queue-only 继续消费剩余 11 条
                rc2 = cli.main([
                    "--config", str(settings),
                    "--output-dir", str(out_dir),
                    "--state-dir", str(st_dir),
                    "sync", "--queue-only", "--summary-only", "--json",
                ])
                self.assertEqual(rc2, 0)
                st2 = state.load_state(cfg.state_file)
                self.assertEqual(len(st2["known"]), 31)
                self.assertEqual(len(st2["pending"]), 0)

    def test_got_variable_no_leak_between_items(self):
        """P0 回归测试：无 ID 条目不得继承上一条目的 author_token / question_id。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out_dir = root / "out"
            st_dir = root / "state"
            cfg = config.SyncConfig(
                output_dir=out_dir,
                state_dir=st_dir,
                browser_profile_dir=root / "prof",
                fetch_gap_seconds=0.0,
                enum_gap_seconds=0.0,
            )
            cfg.ensure_dirs()
            settings = root / "config.json"
            settings.write_text(json.dumps({"fetch_gap_seconds": 0, "enum_gap_seconds": 0}), encoding="utf-8")

            fake_items = [
                {
                    "Url": "https://www.zhihu.com/answer/2001",
                    "Title": "第一条有ID",
                    "Author": {"Name": "甲"},
                    "FavTime": 1700000010,
                    "ContentType": "answer",
                    "Summary": "摘要1",
                },
                {
                    "Url": "https://www.zhihu.com/special/unknown_no_id",
                    "Title": "第二条无ID",
                    "Author": {"Name": "乙"},
                    "FavTime": 1700000020,
                    "ContentType": "unknown",
                    "Summary": "摘要2",
                },
            ]

            class FakeClient:
                def __init__(self, *a, **kw):
                    pass

                def list_favlists(self):
                    return [{"UrlToken": "fav1", "Title": "测试夹", "IsPublic": True}]

                def fetch_favlist_contents(self, token, gap=0.6):
                    return fake_items, True

            def fake_fetch(self, typ, cid):
                if cid == "2001":
                    return {
                        "title": "第一条有ID",
                        "author": "甲",
                        "author_token": "jia-token",
                        "question_id": "8888",
                        "question_title": "第一条有ID",
                        "body": "完整正文1",
                        "_source": "direct",
                    }
                return None

            with mock.patch.dict(os.environ, {"ZHIHU_ACCESS_SECRET": "dummy"}), \
                 mock.patch.object(cli, "ZhihuOpenClient", FakeClient), \
                 mock.patch.object(cli.ContentFetcher, "fetch", fake_fetch):
                rc = cli.main([
                    "--config", str(settings),
                    "--output-dir", str(out_dir),
                    "--state-dir", str(st_dir),
                    "sync", "--no-browser", "--json",
                ])
                self.assertEqual(rc, 0)

            files = sorted((out_dir / "图文类").glob("*.md"))
            self.assertEqual(len(files), 2)
            second_fm = None
            for f in files:
                fm = markdown.read_frontmatter_from_file(f)
                if fm and fm.get("title") == "第二条无ID":
                    second_fm = fm
            self.assertIsNotNone(second_fm)
            self.assertEqual(second_fm.get("author_token"), "")
            self.assertEqual(second_fm.get("question_id"), "")
            self.assertEqual(second_fm.get("full_text"), False)

    def test_instance_lock_prevents_concurrent_write(self):
        with tempfile.TemporaryDirectory() as td:
            lp = Path(td) / "sync.lock"
            with lock.instance_lock(lp):
                with self.assertRaises(lock.LockError):
                    with lock.instance_lock(lp):
                        pass

    def test_detect_browser_returns_existing_or_none(self):
        res = config.detect_browser_path("")
        if res is not None:
            self.assertTrue(Path(res).exists())


    def test_atomic_replace_retries_permission_errors(self):
        src, dst = Path("temp.txt"), Path("result.txt")
        with mock.patch.object(lock.os, "replace", side_effect=[PermissionError, PermissionError, None]) as replace, \
             mock.patch.object(lock.time, "sleep") as sleep:
            lock.atomic_replace(src, dst)
        self.assertEqual(replace.call_args_list, [mock.call(src, dst)] * 3)
        self.assertEqual(sleep.call_args_list, [mock.call(0.1), mock.call(0.2)])

    def test_login_parser_supports_common_options(self):
        parser = cli.build_parser()
        self.assertEqual(parser.parse_args(["login"]).timeout, 180)
        options = ["--config", "settings.json", "--output-dir", "out", "--state-dir", "state", "--json"]
        for argv in (options + ["login", "--timeout", "42"], ["login", "--timeout", "42"] + options):
            with self.subTest(argv=argv):
                args = parser.parse_args(argv)
                self.assertEqual(
                    (args.command, args.timeout, args.config, args.output_dir, args.state_dir, args.json),
                    ("login", 42, "settings.json", "out", "state", True),
                )

    def test_login_cli_success_and_timeout(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            settings = root / "config.json"
            settings.write_text(json.dumps({"browser_profile_dir": "profile"}), encoding="utf-8")
            argv = [
                "login", "--timeout", "42", "--config", str(settings),
                "--output-dir", str(root / "out"), "--state-dir", str(root / "state"), "--json",
            ]
            results = (
                {"ok": True, "logged_in": True, "profile_dir": str(root / "profile")},
                {"ok": False, "logged_in": False, "error": "等待登录超时"},
            )
            for expected_rc, result in enumerate(results):
                with self.subTest(result=result), mock.patch.object(cli, "BrowserSession") as browser:
                    stdout = io.StringIO()

                    def wait_for_login(*, timeout_seconds):
                        self.assertEqual(timeout_seconds, 42)
                        with self.assertRaises(lock.LockError):
                            with lock.instance_lock(root / "state" / "zhihu_sync.lock"):
                                self.fail("登录期间应持有单实例锁")
                        return result

                    browser.return_value.wait_for_login.side_effect = wait_for_login
                    with redirect_stdout(stdout):
                        self.assertEqual(cli.main(argv), expected_rc)
                    self.assertEqual(json.loads(stdout.getvalue()), result)
                    self.assertEqual(browser.call_args.args[1], root / "profile")
                    browser.return_value.wait_for_login.assert_called_once_with(timeout_seconds=42)

    def test_browser_login_polls_and_waits_for_graceful_exit(self):
        for statuses, timeout, expected_ok in (([-1, 401, 200], 10, True), ([401, 401], 3, False)):
            with self.subTest(statuses=statuses):
                session = content.BrowserSession(None, Path("profile"))
                session.proc = proc = mock.Mock()
                session._browser_ws_url = "ws://localhost/browser"
                session.cdp = page = mock.Mock()
                page.evaluate.side_effect = statuses
                browser = mock.Mock()
                proc.wait.return_value = 0
                clock = mock.Mock()
                clock.now = 0
                clock.monotonic.side_effect = lambda: clock.now

                def sleep(seconds):
                    clock.now += seconds

                clock.sleep.side_effect = sleep
                calls = mock.Mock()
                calls.attach_mock(browser, "browser")
                calls.attach_mock(proc, "proc")
                with mock.patch.object(content, "time", clock), \
                     mock.patch.object(session, "_start", return_value=page) as start, \
                     mock.patch.object(content, "_CDPClient", return_value=browser):
                    result = session.wait_for_login(timeout_seconds=timeout)
                self.assertEqual(result["ok"], expected_ok)
                self.assertEqual(result["logged_in"], expected_ok)
                if expected_ok:
                    self.assertEqual(result["profile_dir"], "profile")
                else:
                    self.assertEqual(result["error"], "等待登录超时")
                start.assert_called_once_with("https://www.zhihu.com/signin", timeout)
                self.assertEqual(page.evaluate.call_count, len(statuses))
                self.assertLess(calls.mock_calls.index(mock.call.browser.send("Browser.close", timeout=3)),
                                calls.mock_calls.index(mock.call.proc.wait(timeout=15)))
                proc.terminate.assert_not_called()
                page.close.assert_called_once()

    def test_browser_login_reports_missing_browser_and_dependency(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            browser = root / "browser"
            browser.touch()
            for browser_path, error in ((None, "Chrome/Edge"), (str(browser), "websocket-client")):
                with self.subTest(error=error), mock.patch.dict("sys.modules", {"websocket": None}), \
                     mock.patch.object(content.subprocess, "Popen") as popen:
                    result = content.BrowserSession(browser_path, root / "profile").wait_for_login()
                self.assertFalse(result["ok"])
                self.assertFalse(result["logged_in"])
                self.assertIn(error, result["error"])
                popen.assert_not_called()

    def test_xlsx_temp_file_removed_on_failed_replace(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = config.SyncConfig(root / "out", root / "state", root / "profile")
            workbook_module = mock.Mock()
            workbook_module.Workbook.return_value.active = mock.MagicMock()
            utils_module = mock.Mock()
            with mock.patch.dict("sys.modules", {"openpyxl": workbook_module, "openpyxl.utils": utils_module}), \
                 mock.patch.object(indexer, "atomic_replace", side_effect=PermissionError("occupied")) as replace:
                result = indexer.build_index(cfg)
            tmp_xlsx, dst = replace.call_args.args
            self.assertEqual(dst, cfg.xlsx_file)
            self.assertFalse(tmp_xlsx.exists())
            self.assertFalse(result["xlsx_ok"])
            self.assertIn("occupied", result["xlsx_note"])
            self.assertTrue(cfg.index_csv.is_file())
            self.assertTrue(cfg.index_json.is_file())

    def test_curl_config_escapes_double_quotes_and_backslashes(self):
        value = 'a"b\\c'
        client = openapi.ZhihuOpenClient(value, ua=value)
        completed = mock.Mock(stdout="{}__ZH_HTTP__200", returncode=0)
        with mock.patch.object(openapi.subprocess, "run", return_value=completed) as run:
            self.assertEqual(client._curl_get("https://example.test/" + value), "{}")
            payload = run.call_args.kwargs["input"]
            escaped = r'a\"b\\c'
            self.assertIn(f'url = "https://example.test/{escaped}"', payload)
            self.assertIn(f'user-agent = "{escaped}"', payload)
            self.assertIn(f'header = "Authorization: Bearer {escaped}"', payload)
            with self.assertRaises(openapi.OpenAPIError):
                client._curl_get("https://example.test/\n")
            run.assert_called_once()


class TestPluginIntegration(unittest.TestCase):
    def test_config_resolves_log_directory_and_explicit_empty_disables_it(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            settings = root / "config.json"
            config.write_default_config(settings, log_dir="./logs")
            self.assertEqual(config.load_config(str(settings)).log_dir, root / "logs")
            self.assertEqual(config.load_config(str(settings), log_dir_override="other").log_dir, root / "other")
            self.assertIsNone(config.load_config(str(settings), log_dir_override="").log_dir)
            with mock.patch.object(config, "DEFAULT_HOME_DIR", root / "unused"):
                cfg = config.load_config(log_dir_override="logs")
                self.assertEqual(cfg.log_dir, Path.cwd() / "logs")
            for raw in ({}, {"log_dir": ""}):
                settings.write_text(json.dumps(raw), encoding="utf-8")
                self.assertIsNone(config.load_config(str(settings)).log_dir)

    def test_init_and_status_report_the_log_directory(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            settings = root / "config.json"
            common = ["--config", str(settings), "--json"]
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                self.assertEqual(cli.main(common + [
                    "init", "--output-dir", str(root / "out"), "--state-dir", str(root / "state"),
                    "--log-dir", "logs",
                ]), 0)
            self.assertEqual(json.loads(stdout.getvalue())["log_dir"], str(root / "logs"))
            self.assertTrue((root / "logs").is_dir())
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                self.assertEqual(cli.main(common + ["status"]), 0)
            self.assertEqual(json.loads(stdout.getvalue())["log_dir"], str(root / "logs"))
            self.assertEqual(list((root / "logs").iterdir()), [])

    def test_commands_append_one_json_line_each_without_access_secret(self):
        fake_secret = 'test-only-secret-"with-\\escaped\\-chars'
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            settings = root / "config.json"
            settings.write_text(json.dumps({
                "output_dir": "out", "state_dir": "state", "log_dir": "unused-logs",
            }), encoding="utf-8")
            common = ["--config", str(settings), "--json"]
            log_option = ["--log-dir", "logs"]
            run_at = datetime(2026, 1, 2, 12, 30).astimezone()
            with mock.patch.object(cli, "datetime") as clock, \
                 mock.patch.dict(os.environ, {"ZHIHU_ACCESS_SECRET": fake_secret}), \
                 mock.patch.object(cli, "ZhihuOpenClient") as client, \
                 mock.patch.object(cli, "BrowserSession") as browser, redirect_stdout(io.StringIO()):
                clock.now.return_value = run_at
                favlists = client.return_value.list_favlists
                favlists.return_value = [
                    {"UrlToken": "test-fav", "Title": f"echo: {fake_secret}", "IsPublic": False},
                ]
                browser.return_value.wait_for_login.return_value = {"ok": True}
                calls = [
                    log_option + ["check"],
                    ["index"] + log_option,
                    ["sync", "--queue-only", "--summary-only"] + log_option,
                    ["login"] + log_option,
                    ["bootstrap"] + log_option,
                    ["upgrade", "--no-browser"] + log_option,
                ]
                for argv in calls:
                    with self.subTest(argv=argv):
                        self.assertEqual(cli.main(common + argv), 0)
                # 上游错误片段可能只有密钥的前缀，日志也不能写入这段原文。
                favlists.side_effect = openapi.OpenAPIError("echo: " + fake_secret[:16])
                self.assertEqual(cli.main(common + ["check"] + log_option), 3)
                self.assertEqual(cli.main(common + ["check", "--log-dir", ""]), 3)

            self.assertFalse((root / "unused-logs").exists())
            raw = (root / "logs" / "sync_20260102.log").read_text(encoding="utf-8")
            self.assertNotIn(fake_secret[:16], raw)
            self.assertTrue(raw.endswith("\n"))
            rows = [json.loads(line) for line in raw.splitlines()]
            self.assertEqual([row["command"] for row in rows], [
                "check", "index", "sync", "login", "bootstrap", "upgrade", "check",
            ])
            self.assertEqual([row["exit_code"] for row in rows], [0, 0, 0, 0, 0, 0, 3])
            for row in rows:
                self.assertEqual(set(row), {"ts", "command", "exit_code", "result"})
                self.assertEqual(row["ts"], run_at.isoformat())
                self.assertIsInstance(row["result"], dict)
            self.assertEqual(rows[0]["result"]["favlists"][0]["title"], "echo: [REDACTED]")

    def test_invalid_log_directory_does_not_change_exit_codes(self):
        with tempfile.TemporaryDirectory() as td, redirect_stdout(io.StringIO()):
            root = Path(td)
            (root / "file").touch()
            settings = root / "config.json"
            settings.write_text(json.dumps({
                "output_dir": "out", "state_dir": "state", "log_dir": "file",
            }), encoding="utf-8")
            common = ["--config", str(settings), "--json"]
            with mock.patch.object(cli, "load_secret", return_value=None):
                self.assertEqual(cli.main(common + ["index"]), 0)
                self.assertEqual(cli.main(common + ["check"]), 2)

    def test_load_secret_uses_windows_registry_only_when_process_value_is_blank(self):
        env_var = "TEST_ZHIHU_SECRET"
        with mock.patch.object(openapi, "os") as mocked_os, mock.patch.object(
            openapi, "_read_windows_user_env", return_value="registry-fixture"
        ) as read:
            mocked_os.name = "nt"
            mocked_os.environ = {}
            self.assertEqual(openapi.load_secret(env_var), "registry-fixture")
            read.assert_called_once_with(env_var)
            read.reset_mock()
            mocked_os.environ = {env_var: "  process-fixture  "}
            self.assertEqual(openapi.load_secret(env_var), "process-fixture")
            read.assert_not_called()
            mocked_os.environ = {env_var: " "}
            self.assertEqual(openapi.load_secret(env_var), "registry-fixture")
            mocked_os.name = "posix"
            read.reset_mock()
            self.assertIsNone(openapi.load_secret(env_var))
            read.assert_not_called()

    def test_windows_user_registry_reader_uses_read_only_access(self):
        registry = mock.MagicMock()
        registry.QueryValueEx.return_value = ("  fixture-value  ", 1)
        with mock.patch.object(openapi, "os", name="windows_os") as mocked_os, \
             mock.patch.dict("sys.modules", {"winreg": registry}):
            mocked_os.name = "nt"
            self.assertEqual(openapi._read_windows_user_env("TEST_VALUE"), "fixture-value")
            registry.OpenKey.assert_called_once_with(registry.HKEY_CURRENT_USER, "Environment", 0, registry.KEY_READ)
            registry.QueryValueEx.assert_called_once_with(
                registry.OpenKey.return_value.__enter__.return_value, "TEST_VALUE"
            )
            registry.QueryValueEx.side_effect = FileNotFoundError
            self.assertIsNone(openapi._read_windows_user_env("TEST_VALUE"))
            registry.SetValueEx.assert_not_called()

    def test_plugin_manifest_and_standard_skill_path(self):
        root = Path(__file__).resolve().parents[1]
        manifest = json.loads((root / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["name"], "zhihu-sync")
        self.assertEqual(manifest["displayName"], "Zhihu Sync")
        self.assertTrue(manifest["description"].strip())
        self.assertEqual(len(manifest["suggestedPrompts"]), 3)
        self.assertTrue(all(prompt.strip() for prompt in manifest["suggestedPrompts"]))
        self.assertTrue((root / "skills" / "zhihu-sync" / "SKILL.md").is_file())
        self.assertFalse((root / "skill").exists())


class TestReleaseRegressions(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.settings = self.root / "config.json"
        self.settings.write_text(json.dumps({
            "output_dir": "out", "state_dir": "state", "fetch_gap_seconds": 0,
        }), encoding="utf-8")

    def run_cli(self, *args, as_json=True):
        stdout = io.StringIO()
        argv = ["--config", str(self.settings), *args]
        with redirect_stdout(stdout):
            rc = cli.main(argv + (["--json"] if as_json else []))
        output = stdout.getvalue()
        return rc, json.loads(output) if as_json else output

    def test_no_browser_fetches_articles_until_direct_circuit_breaks(self):
        browser = mock.Mock()
        fetcher = content.ContentFetcher(
            browser, no_browser=True, article_prefer_browser=True, direct_fail_threshold=3,
        )
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = b'{"content": "body"}'
        blocked = HTTPError("https://example.test", 403, "Forbidden", None, None)
        with mock.patch.object(content._DIRECT_OPENER, "open", side_effect=[
            response, blocked, blocked, blocked,
        ]) as request, mock.patch.object(content.time, "sleep"):
            self.assertEqual(fetcher.fetch("article", "1")["_source"], "direct")
            for cid in ("2", "3", "4"):
                self.assertIsNone(fetcher.fetch("article", cid))
            self.assertEqual(request.call_count, 4)
        browser.fetch.assert_not_called()

    def test_sync_dead_letters_after_three_persisted_failures(self):
        state_path = self.root / "state" / "sync_state.json"
        state_path.parent.mkdir()
        state_path.write_text('{"pending": []}', encoding="utf-8")  # 旧版本状态
        item = {
            "Url": "https://www.zhihu.com/answer/123", "Title": "测试",
            "FavTime": 1700000000, "ContentType": "answer",
            "Author": {"Name": "作者"}, "Summary": "摘要",
        }
        error = "写盘失败" * 100
        with mock.patch.object(cli, "load_secret", return_value="fixture"), \
             mock.patch.object(cli, "ZhihuOpenClient") as client, \
             mock.patch.object(cli, "write_markdown_archive", side_effect=OSError(error)) as write:
            api = client.return_value
            api.fetch_favlist_contents.return_value = ([item], True)
            api.list_favlists.return_value = [{"UrlToken": "fav1", "Title": "原收藏夹"}]
            self.assertEqual(self.run_cli("status")[1]["failed_count"], 0)
            for attempt in (1, 2, 3):
                with self.subTest(attempt=attempt):
                    rc, result = self.run_cli("sync", "--summary-only")
                    self.assertEqual(rc, 4)
                    self.assertEqual(result["write_errors"], 1)
                    self.assertEqual(result["pending_left"], int(attempt < 3))
                    saved = state.load_state(state_path)
                    entry, = saved["pending" if attempt < 3 else "failed"]
                    self.assertEqual(entry["attempts"], attempt)
                    self.assertEqual(entry["last_error"], error[:300])
                    self.assertIsInstance(entry["last_failed_at"], int)
                    for field in ("dead_lettered", "failed_count"):
                        self.assertEqual(result[field], int(attempt == 3))
                        self.assertEqual(saved["last_run"][field], result[field])
            api.list_favlists.return_value = [{"UrlToken": "fav2", "Title": "新收藏夹"}]
            rc, result = self.run_cli("sync", "--summary-only")
            self.assertEqual(rc, 0)
            self.assertEqual(result["enqueued"], 0)
            self.assertEqual(result["dead_lettered"], 0)
            self.assertEqual(result["failed_count"], 1)
            self.assertEqual(write.call_count, 3)
        saved = state.load_state(state_path)
        self.assertEqual(saved["pending"], [])
        self.assertEqual(saved["failed"][0]["collections"], ["原收藏夹", "新收藏夹"])
        self.assertEqual(self.run_cli("status")[1]["failed_count"], 1)

    def test_sync_retry_failed_persists_requeue_before_enumeration_and_archives_item(self):
        cfg = config.load_config(str(self.settings))
        item = {
            "key": "answer:123", "url": "https://www.zhihu.com/answer/123",
            "fav_ts": 1700000000, "summary": "摘要", "attempts": 3,
            "last_error": "写盘失败", "last_failed_at": 1700000010,
        }
        state.save_state(cfg.state_file, {"failed": [item]})
        rc, status = self.run_cli("status")
        self.assertEqual(rc, 0)
        self.assertEqual(status["failed_items"], [
            {"key": "answer:123", "attempts": 3, "last_error": "写盘失败"},
        ])

        def list_favlists():
            saved = state.load_state(cfg.state_file)
            self.assertEqual(saved["failed"], [])
            queued, = saved["pending"]
            self.assertEqual(queued["key"], item["key"])
            self.assertEqual(queued["attempts"], 0)
            self.assertNotIn("last_error", queued)
            self.assertNotIn("last_failed_at", queued)
            return []

        with mock.patch.object(cli, "load_secret", return_value="fixture"), \
             mock.patch.object(cli, "ZhihuOpenClient") as client:
            client.return_value.list_favlists.side_effect = list_favlists
            rc, result = self.run_cli("sync", "--retry-failed", "--summary-only")
            client.return_value.list_favlists.assert_called_once_with()

        self.assertEqual(rc, 0)
        self.assertEqual(result["retried_failed"], 1)
        self.assertIs(result["retry_applied"], True)
        self.assertEqual(result["processed"], 1)
        self.assertEqual(result["failed_count"], 0)
        saved = state.load_state(cfg.state_file)
        self.assertEqual(saved["pending"], [])
        self.assertEqual(saved["last_run"]["retried_failed"], 1)
        self.assertTrue((cfg.output_dir / saved["known"][item["key"]]["file"]).is_file())
        self.assertEqual(self.run_cli("status")[1]["failed_items"], [])

    def test_retry_failed_dry_run_deduplicates_and_sorts_pending(self):
        cfg = config.load_config(str(self.settings))
        pending = {"key": "answer:3", "fav_ts": 30, "attempts": 1}
        retry = {
            "key": "answer:2", "fav_ts": 20, "attempts": 3,
            "last_error": "写盘失败", "last_failed_at": 25, "collections": ["原收藏夹"],
        }
        original = {
            "known": {"answer:1": {}},
            "pending": [pending],
            "failed": [
                {"key": "answer:1", "fav_ts": 10},
                retry,
                {"key": "answer:2", "fav_ts": 21},
                {"key": "answer:3", "fav_ts": 30},
                {"key": "", "fav_ts": 40},
            ],
        }
        cfg.state_file.parent.mkdir()
        original_bytes = json.dumps(original).encode("utf-8") + b"\n"
        cfg.state_file.write_bytes(original_bytes)

        rc, result = self.run_cli("sync", "--queue-only", "--retry-failed", "--dry-run")
        self.assertEqual(rc, 0)
        self.assertEqual(result["retried_failed"], 1)
        self.assertIs(result["retry_applied"], False)
        self.assertEqual(cfg.state_file.read_bytes(), original_bytes)

        saved = state.load_state(cfg.state_file)
        expected = {"key": "answer:2", "fav_ts": 20, "attempts": 0, "collections": ["原收藏夹"]}
        ready, dropped = state.plan_requeue_failed_items(saved)
        self.assertEqual((ready, dropped), ([expected], 4))
        self.assertIs(ready[0]["collections"], saved["failed"][1]["collections"])
        self.assertEqual(saved["failed"], original["failed"])
        self.assertEqual(saved["pending"], [pending])

        self.assertEqual(state.requeue_failed_items(saved, apply=True), 1)
        self.assertEqual(saved["failed"], [])
        self.assertEqual(saved["pending"], [expected, pending])

    def test_retry_failed_dry_run_persists_discovery(self):
        cfg = config.load_config(str(self.settings))
        failed = {"key": "answer:1", "fav_ts": 10, "attempts": 3, "last_error": "写盘失败"}
        state.save_state(cfg.state_file, {"failed": [failed]})
        with mock.patch.object(cli, "load_secret", return_value="fixture"), \
             mock.patch.object(cli, "ZhihuOpenClient") as client:
            api = client.return_value
            api.list_favlists.return_value = [{"UrlToken": "fav1", "Title": "收藏夹"}]
            api.fetch_favlist_contents.return_value = ([
                {"Url": "https://www.zhihu.com/answer/2", "FavTime": 20},
            ], True)
            rc, result = self.run_cli("sync", "--retry-failed", "--dry-run")

        self.assertEqual(rc, 0)
        self.assertEqual(result["retried_failed"], 1)
        self.assertIs(result["retry_applied"], False)
        saved = state.load_state(cfg.state_file)
        self.assertEqual(saved["failed"], [failed])
        self.assertEqual([item["key"] for item in saved["pending"]], ["answer:2"])
        self.assertEqual(saved["favlists"]["fav1"]["checkpoint_ts"], 20)
        self.assertTrue(cfg.record_file.is_file())

    def test_urllib_retries_503_with_backoff_and_fresh_timestamp(self):
        url = "https://example.test"
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = b"{}"
        errors = [HTTPError(url, 503, "Unavailable", None, io.BytesIO(b"busy")) for _ in range(2)]
        client = openapi.ZhihuOpenClient("fixture")
        with mock.patch.object(openapi._DIRECT_OPENER, "open", side_effect=[*errors, response]) as request, \
             mock.patch.object(openapi.time, "time", side_effect=[100, 102, 106]), \
             mock.patch.object(openapi.time, "sleep") as sleep:
            self.assertEqual(client._urllib_get(url), "{}")
        self.assertEqual(sleep.call_args_list, [mock.call(2), mock.call(4)])
        self.assertEqual(
            [call.args[0].get_header("X-request-timestamp") for call in request.call_args_list],
            ["100", "102", "106"],
        )

    def test_urllib_does_not_retry_403(self):
        url = "https://example.test"
        error = HTTPError(url, 403, "Forbidden", None, io.BytesIO(b"denied"))
        client = openapi.ZhihuOpenClient("fixture")
        with mock.patch.object(openapi._DIRECT_OPENER, "open", side_effect=error) as request, \
             mock.patch.object(openapi.time, "sleep") as sleep:
            with self.assertRaisesRegex(openapi.OpenAPIError, "HTTP 403: denied"):
                client._urllib_get(url)
        request.assert_called_once()
        sleep.assert_not_called()

    def test_urllib_exhausted_network_retries_allow_curl_fallback(self):
        client = openapi.ZhihuOpenClient("fixture", transport="auto")
        with mock.patch.object(openapi._DIRECT_OPENER, "open", side_effect=[
            URLError("network"), TimeoutError("timeout"), OSError("socket"),
        ]) as request, mock.patch.object(openapi.time, "sleep") as sleep, \
             mock.patch.object(client, "_curl_get", return_value='{"Data": {"Items": []}}'):
            self.assertEqual(client.get("/test"), {"Items": []})
        self.assertEqual(request.call_count, 3)
        self.assertEqual(sleep.call_args_list, [mock.call(2), mock.call(4)])

    def test_urllib_exhausted_http_retries_raise_openapi_error(self):
        url = "https://example.test"
        errors = [HTTPError(url, 429, "Rate limit", None, io.BytesIO(b"busy")) for _ in range(3)]
        client = openapi.ZhihuOpenClient("fixture")
        with mock.patch.object(openapi._DIRECT_OPENER, "open", side_effect=errors) as request, \
             mock.patch.object(openapi.time, "sleep") as sleep:
            with self.assertRaisesRegex(openapi.OpenAPIError, "HTTP 429"):
                client._urllib_get(url)
        self.assertEqual(request.call_count, 3)
        self.assertEqual(sleep.call_args_list, [mock.call(2), mock.call(4)])

    def test_config_parses_string_booleans(self):
        for value, expected in (("false", False), ("  YeS  ", True), (False, False)):
            with self.subTest(value=value):
                self.settings.write_text(json.dumps({"article_prefer_browser": value}), encoding="utf-8")
                self.assertIs(config.load_config(str(self.settings)).article_prefer_browser, expected)

    def test_config_rejects_invalid_json_root_and_field_values(self):
        for raw in ("{", "null", "[]", '{"transport": "wget"}',
                    '{"article_prefer_browser": "maybe"}', '{"article_prefer_browser": 1}',
                    '{"favlist_tokens": "abc"}', '{"favlist_tokens": [1]}',
                    '{"browser_port": true}', '{"max_items_per_run": 1.5}',
                    '{"direct_fail_threshold": 0}', '{"overlap_window_seconds": -1}',
                    '{"fetch_gap_seconds": true}', '{"enum_gap_seconds": "nan"}'):
            with self.subTest(raw=raw):
                self.settings.write_text(raw, encoding="utf-8")
                with self.assertRaises(config.ConfigError):
                    config.load_config(str(self.settings))
        with self.assertRaises(config.ConfigError):
            config.load_config(str(self.root))

    def test_default_config_resolves_relative_state_from_current_directory(self):
        config.write_default_config(self.settings, state_dir="runtime/state")
        cfg = config.load_config(str(self.settings))
        self.assertEqual(cfg.state_dir, Path.cwd().resolve() / "runtime" / "state")
        self.assertEqual(cfg.browser_profile_dir, Path.cwd().resolve() / "runtime" / "browser_profile")

    def test_config_rejects_non_string_path_and_secret_fields(self):
        invalid_fields = {
            "output_dir": 123,
            "state_dir": False,
            "log_dir": ["x"],
            "browser_path": True,
            "browser_profile_dir": 99,
            "secret_env_var": 123,
        }
        for field, value in invalid_fields.items():
            with self.subTest(field=field):
                self.settings.write_text(json.dumps({field: value}), encoding="utf-8")
                with self.assertRaisesRegex(config.ConfigError, f"配置项 {field} 必须为字符串"):
                    config.load_config(str(self.settings))

        self.settings.write_text(json.dumps(dict.fromkeys(invalid_fields)), encoding="utf-8")
        cfg = config.load_config(str(self.settings))
        self.assertEqual(cfg.output_dir, Path.cwd() / "zhihu_output")
        self.assertEqual(cfg.state_dir, config.DEFAULT_HOME_DIR / "state")
        self.assertEqual(cfg.browser_profile_dir, config.DEFAULT_HOME_DIR / "browser_profile")
        self.assertIsNone(cfg.log_dir)
        self.assertEqual(cfg.secret_env_var, "ZHIHU_ACCESS_SECRET")

    def test_cli_reports_config_error_as_json(self):
        self.settings = self.root / "test-fixture-secret.json"
        self.settings.write_text("{", encoding="utf-8")
        with mock.patch.object(cli, "load_secret", return_value="test-fixture-secret"):
            rc, result = self.run_cli("status", "--log-dir", "logs")
        self.assertEqual(rc, 1)
        self.assertEqual(set(result), {"ok", "error"})
        self.assertFalse(result["ok"])
        self.assertIn("JSON", result["error"])
        self.assertIn("[REDACTED].json", result["error"])
        self.assertFalse((self.root / "logs").exists())

    def test_cli_redacts_exceptions_in_json_terminal_and_run_log(self):
        with mock.patch.object(cli, "load_secret", return_value="test-fixture-secret"), \
             mock.patch.object(cli, "build_index", side_effect=RuntimeError("echo test-fixture-secret")):
            rc, result = self.run_cli("index", "--log-dir", "logs")
            self.assertEqual(rc, 1)
            self.assertEqual(result, {"ok": False, "error": "echo [REDACTED]"})
            rc, terminal = self.run_cli("index", as_json=False)
            self.assertEqual(rc, 1)
            self.assertIn("error: echo [REDACTED]", terminal)
        log, = (self.root / "logs").glob("sync_*.log")
        entry = json.loads(log.read_text(encoding="utf-8"))
        self.assertEqual(entry["exit_code"], 1)
        self.assertEqual(entry["result"], result)

    def test_cli_catches_init_and_status_failures_without_run_logs(self):
        blocker = self.root / "file"
        blocker.touch()
        with mock.patch.object(cli, "load_state", side_effect=OSError("unreadable state")):
            self.assertEqual(self.run_cli("status", "--log-dir", "logs"),
                             (1, {"ok": False, "error": "unreadable state"}))
        rc, result = self.run_cli(
            "init", "--output-dir", str(blocker), "--state-dir", str(self.root / "state"), "--log-dir", "logs",
        )
        self.assertEqual(rc, 1)
        self.assertFalse(result["ok"])
        self.assertFalse((self.root / "logs").exists())

    def test_upgrade_streams_long_frontmatter(self):
        cfg = config.load_config(str(self.settings))
        cfg.ensure_dirs()
        path = cfg.articles_dir / "summary.md"
        meta = {
            "full_text": False, "url": "https://zhuanlan.zhihu.com/p/123", "type_en": "article",
            **{f"extra_{i}": "value" for i in range(230)},
        }
        path.write_text(markdown.build_frontmatter(meta) + "\n摘要\n", encoding="utf-8")
        with mock.patch.object(Path, "read_text", side_effect=AssertionError("禁止全量读取")), \
             mock.patch.object(content.ContentFetcher, "fetch", return_value={"body": "完整正文"}):
            rc, result = self.run_cli("upgrade", "--no-browser")
        self.assertEqual(rc, 0)
        self.assertEqual(result["upgraded"], 1)
        self.assertIs(markdown.read_frontmatter_from_file(path)["full_text"], True)
        self.assertIn("完整正文", path.read_text(encoding="utf-8"))

    def test_frontmatter_stops_at_the_1000_line_limit(self):
        path = self.root / "summary.md"
        header = "---\nfull_text: false\n" + "# comment\n" * 997
        path.write_text(header + "---\n", encoding="utf-8")
        self.assertEqual(markdown.read_frontmatter_from_file(path), {"full_text": False})
        self.assertIsNone(markdown.read_frontmatter_from_file(path, max_lines=999))
        path.write_text(header + "# another line\n---\n", encoding="utf-8")
        self.assertIsNone(markdown.read_frontmatter_from_file(path))

    def test_index_excludes_empty_questions_from_groups(self):
        cfg = config.load_config(str(self.settings))
        cfg.ensure_dirs()
        for i, meta in enumerate(({"type_en": "article"}, {"type_en": "pin"}, {"question_id": "123"})):
            path = cfg.articles_dir / f"{i}.md"
            path.write_text(markdown.build_frontmatter(meta), encoding="utf-8")
        self.assertEqual(indexer.build_index(cfg)["total"], 3)
        report = cfg.groups_md.read_text(encoding="utf-8")
        self.assertIn("独立问题数：**1**（其中 0 个", report)
        self.assertNotIn("| 2 |  | - |", report)


if __name__ == "__main__":
    unittest.main()
