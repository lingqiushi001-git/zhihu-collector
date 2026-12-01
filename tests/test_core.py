"""zhihu-sync 核心逻辑单元测试（使用标准库 unittest，零第三方依赖）。"""
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest import mock

from zhihu_sync_cli import cli, config, content, indexer, lock, markdown, openapi, state


class TestCoreFixes(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
