"""正文抓取器：内部接口免登录直连 + 跨平台 Chromium CDP 回落。"""
import json
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import urlsplit

from .markdown import h2t, html_to_md
from .openapi import DEFAULT_UA

INTERNAL_ENDPOINTS = {
    "answer": "https://www.zhihu.com/api/v4/answers/{id}?include=content%2Cexcerpt%2Cauthor%2Cquestion",
    "article": "https://www.zhihu.com/api/v4/articles/{id}",
    "pin": "https://www.zhihu.com/api/v4/pins/{id}",
    "zvideo": "https://www.zhihu.com/api/v4/zvideos/{id}",
}

_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

_LOGIN_STATUS_JS = (
    "(async()=>{const host=location.hostname;"
    "if(host!=='zhihu.com'&&!host.endsWith('.zhihu.com'))return -1;"
    "try{const r=await fetch('https://www.zhihu.com/api/v4/me',"
    "{credentials:'include',cache:'no-store',redirect:'error'});return r.status}catch(e){return -1}})()"
)


def _pin_text(content_list: Any) -> str:
    parts = []
    for blk in content_list or []:
        if not isinstance(blk, dict):
            continue
        for key in ("own_text", "title", "text", "content"):
            v = blk.get(key)
            if isinstance(v, str) and v.strip():
                parts.append(v.strip())
    return "\n\n".join(parts)


def normalize_content(typ: str, raw: Any) -> Optional[Dict[str, Any]]:
    """把内部接口返回的 JSON 规范化为结构化字典，失败返回 None。"""
    if not isinstance(raw, dict):
        return None
    if raw.get("error"):
        return None

    au = raw.get("author") or {}
    author = (au.get("name") or "").strip()
    extra = {
        "author_token": (au.get("url_token") or "").strip(),
        "author_id": str(au.get("id") or "").strip(),
        "question_id": "",
        "question_title": "",
        "created_time": raw.get("created_time") or "",
        "voteup": raw.get("voteup_count") or "",
    }

    title, body = "", ""
    if typ == "answer":
        q = raw.get("question") or {}
        title = q.get("title", "")
        extra["question_id"] = str(q.get("id") or "")
        extra["question_title"] = q.get("title", "") or ""
        body = html_to_md(raw.get("content", ""))
    elif typ == "article":
        title = raw.get("title", "")
        body = html_to_md(raw.get("content", ""))
    elif typ == "pin":
        blocks = raw.get("content", []) or []
        title = raw.get("excerpt_title", "") or (
            blocks[0].get("title", "") if blocks and isinstance(blocks[0], dict) else ""
        )
        body = _pin_text(blocks)
    elif typ == "zvideo":
        title = raw.get("title", "")
        desc = raw.get("description", "") or raw.get("excerpt", "")
        body = (h2t(desc) + "\n\n（视频内容，无正文文本）") if desc else "（视频内容，无正文文本）"
    else:
        title = raw.get("title", "")
        c = raw.get("content", "")
        body = html_to_md(c) if isinstance(c, str) else ""

    if not body:
        return None

    out = {"title": h2t(title), "author": author, "body": body}
    out.update(extra)
    return out


class _CDPClient:
    def __init__(self, ws_url: str, timeout: float = 60):
        import websocket  # optional dependency

        self._closed = False
        self._timeout_errors = (
            TimeoutError, socket.timeout, getattr(websocket, "WebSocketTimeoutException", TimeoutError),
        )
        self.ws = websocket.create_connection(ws_url, timeout=timeout, suppress_origin=True)
        self.ws.settimeout(60)
        self._id = 0
        self._lock = threading.Lock()
        self._pending: Dict[int, list] = {}
        threading.Thread(target=self._recv_loop, daemon=True).start()

    def _recv_loop(self) -> None:
        while True:
            try:
                msg = self.ws.recv()
            except self._timeout_errors:
                if self._closed:
                    break
                continue
            except Exception:
                self._closed = True
                break
            try:
                data = json.loads(msg)
            except Exception:
                continue
            mid = data.get("id")
            pending = self._pending.get(mid)
            if pending is not None:
                pending.append(data)

    def send(self, method: str, params: Optional[dict] = None, timeout: float = 90) -> dict:
        if self._closed:
            raise ConnectionError("CDP 连接已断开")
        with self._lock:
            self._id += 1
            mid = self._id
            self._pending[mid] = []
        deadline = time.monotonic() + timeout
        try:
            msg = json.dumps({"id": mid, "method": method, "params": params or {}})
            try:
                self.ws.send(msg)
            except Exception:
                self._closed = True
                raise
            while time.monotonic() < deadline:
                if self._pending[mid]:
                    return self._pending[mid].pop(0)
                if self._closed:
                    raise ConnectionError("CDP 连接已断开")
                time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
            raise TimeoutError(f"CDP method {method} timeout")
        finally:
            self._pending.pop(mid, None)

    def evaluate(self, expr: str, timeout: float = 90) -> Any:
        res = self.send(
            "Runtime.evaluate",
            {"expression": expr, "returnByValue": True, "awaitPromise": True},
            timeout=timeout,
        )
        return res.get("result", {}).get("result", {}).get("value")

    def close(self) -> None:
        self._closed = True
        try:
            self.ws.close()
        except Exception:
            pass


def _http_get_json(url: str, timeout: float = 10) -> Any:
    with _DIRECT_OPENER.open(url, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


class BrowserSession:
    """惰性启动的跨平台 Chrome/Edge CDP 会话（仅在需要时启动，退出时优雅关闭保存 cookie）。"""

    def __init__(self, browser_path: Optional[str], profile_dir: Path, port: int = 9228):
        self.browser_path = browser_path
        self.profile_dir = Path(profile_dir)
        self.port = port
        self.proc: Optional[subprocess.Popen] = None
        self.cdp: Optional[_CDPClient] = None
        self._browser_ws_url: Optional[str] = None
        self.unavailable_reason: Optional[str] = None
        self.logged_in: bool = False

    def _start(self, url: str, deadline: float) -> Optional[_CDPClient]:
        if self.unavailable_reason:
            return None
        if self.cdp is not None:
            return self.cdp
        if not self.browser_path or not Path(self.browser_path).exists():
            self.unavailable_reason = "未检测到可用的 Chrome/Edge 浏览器"
            return None
        try:
            import websocket  # noqa: F401
        except ImportError:
            self.unavailable_reason = "缺少 websocket-client 依赖"
            return None

        try:
            # 避免连接或关闭已经占用调试端口的其他浏览器。
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", self.port))
            self.profile_dir.mkdir(parents=True, exist_ok=True)
            self.proc = subprocess.Popen(
                [
                    self.browser_path,
                    f"--remote-debugging-port={self.port}",
                    f"--user-data-dir={self.profile_dir}",
                    "--no-first-run",
                    "--no-default-browser-check",
                    url,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            debugger = f"http://127.0.0.1:{self.port}"
            while time.monotonic() < deadline:
                if self.proc.poll() is not None:
                    raise RuntimeError("浏览器在调试端口就绪前退出")
                try:
                    if not self._browser_ws_url:
                        version = _http_get_json(
                            f"{debugger}/json/version", timeout=min(2, max(0.001, deadline - time.monotonic()))
                        )
                        self._browser_ws_url = version["webSocketDebuggerUrl"]
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    targets = _http_get_json(f"{debugger}/json", timeout=min(2, remaining))
                    pages = [target for target in targets if target.get("type") == "page"]
                    if pages:
                        page = next(
                            (target for target in pages if urlsplit(target.get("url") or "").hostname == "www.zhihu.com"),
                            pages[0],
                        )
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        self.cdp = _CDPClient(page["webSocketDebuggerUrl"], timeout=min(5, remaining))
                        return self.cdp
                except (OSError, ValueError, KeyError):
                    pass
                time.sleep(min(0.25, max(0.0, deadline - time.monotonic())))
            self.unavailable_reason = f"浏览器调试端口 {self.port} 或标签页启动超时"
        except Exception as exc:
            self.unavailable_reason = f"浏览器启动失败: {exc}"
        return None

    def ensure(self) -> Optional[_CDPClient]:
        if self.cdp is not None:
            return self.cdp
        cdp = self._start("https://www.zhihu.com/", time.monotonic() + 30)
        if cdp is None:
            self.close()
            return None

        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            try:
                status = cdp.evaluate(_LOGIN_STATUS_JS, timeout=min(5, max(0.001, deadline - time.monotonic())))
                if status is not None and status != -1:
                    self.logged_in = status == 200
                    break
            except Exception:
                pass
            time.sleep(min(1, max(0.0, deadline - time.monotonic())))
        return cdp

    def wait_for_login(self, timeout_seconds: int = 180, poll_interval: float = 2.0) -> dict:
        """等待用户在独立浏览器配置中登录，并在写入登录态后退出。"""
        self.logged_in = False
        error = "等待登录超时"
        deadline = time.monotonic() + timeout_seconds
        try:
            if timeout_seconds > 0:
                cdp = self._start("https://www.zhihu.com/signin", deadline)
                if cdp is None:
                    if time.monotonic() < deadline:
                        error = self.unavailable_reason or "无法启动浏览器"
                else:
                    while (remaining := deadline - time.monotonic()) > 0:
                        next_poll = time.monotonic() + poll_interval
                        try:
                            status = cdp.evaluate(_LOGIN_STATUS_JS, timeout=min(10, remaining))
                            if status == 200:
                                self.logged_in = True
                                break
                        except Exception:
                            # 登录跳转时页面执行上下文可能暂时不可用。
                            pass
                        time.sleep(max(0.0, min(next_poll, deadline) - time.monotonic()))
        finally:
            closed_gracefully = self.close()

        if self.logged_in and closed_gracefully:
            return {"ok": True, "logged_in": True, "profile_dir": str(self.profile_dir)}
        if self.logged_in:
            self.logged_in = False
            error = "浏览器未正常退出，无法确认登录态已保存"
        return {"ok": False, "logged_in": False, "error": error}

    def fetch(self, typ: str, cid: str) -> Optional[dict]:
        tpl = INTERNAL_ENDPOINTS.get(typ)
        if not tpl:
            return None
        cdp = self.ensure()
        if not cdp:
            return None
        url = tpl.format(id=cid)
        js = (
            "(async()=>{try{const r=await fetch(%s,{credentials:'include',"
            "headers:{'x-api-version':'3.0.91'}});if(r.status!==200)return null;"
            "return await r.json()}catch(e){return null}})()" % json.dumps(url)
        )
        try:
            return cdp.evaluate(js, timeout=45)
        except Exception:
            return None

    def close(self) -> bool:
        proc, self.proc = self.proc, None
        page, self.cdp = self.cdp, None
        ws_url, self._browser_ws_url = self._browser_ws_url, None
        if not proc:
            return True

        browser = None
        try:
            if ws_url:
                browser = _CDPClient(ws_url, timeout=3)
                browser.send("Browser.close", timeout=3)
        except Exception:
            # Chromium 可能先关闭调试连接，再结束进程。
            pass
        finally:
            if browser:
                browser.close()
            if page:
                page.close()

        try:
            return proc.wait(timeout=15 if browser else 1) == 0
        except (OSError, subprocess.TimeoutExpired):
            pass
        for method in ("terminate", "kill"):
            try:
                getattr(proc, method)()
                proc.wait(timeout=5)
                break
            except (OSError, subprocess.TimeoutExpired):
                pass
        return False


class ContentFetcher:
    """带会话级熔断策略的内容抓取器。"""

    def __init__(
        self,
        browser: Optional[BrowserSession] = None,
        article_prefer_browser: bool = True,
        direct_fail_threshold: int = 3,
        no_browser: bool = False,
        cdp_fail_threshold: int = 3,
    ):
        self.browser = browser
        self.article_prefer_browser = article_prefer_browser
        self.direct_fail_threshold = direct_fail_threshold
        self.cdp_fail_threshold = cdp_fail_threshold
        self.no_browser = no_browser
        self._direct_blocked_types: set = set()
        self._direct_consec_fails: Dict[str, int] = {}
        self._cdp_consec_fails = 0
        self._cdp_blocked = False

    def _direct_fetch(self, typ: str, cid: str, timeout: int = 20, retries: int = 2) -> Optional[dict]:
        tpl = INTERNAL_ENDPOINTS.get(typ)
        if not tpl:
            return None
        for attempt in range(retries):
            req = urllib.request.Request(tpl.format(id=cid))
            req.add_header("User-Agent", DEFAULT_UA)
            req.add_header("x-api-version", "3.0.91")
            req.add_header("Accept", "application/json")
            try:
                with _DIRECT_OPENER.open(req, timeout=timeout) as resp:
                    data = json.loads(resp.read().decode("utf-8", "replace"))
                self._direct_consec_fails[typ] = 0
                return data
            except urllib.error.HTTPError as exc:
                if exc.code in (403, 429):
                    self._direct_consec_fails[typ] = self._direct_consec_fails.get(typ, 0) + 1
                    if self._direct_consec_fails[typ] >= self.direct_fail_threshold:
                        self._direct_blocked_types.add(typ)
                        return None
                    if attempt + 1 < retries:
                        time.sleep(2 * (attempt + 1))
                    continue
                return None
            except Exception:
                if attempt + 1 < retries:
                    time.sleep(1)
                continue
        return None

    def fetch(self, typ: str, cid: str) -> Optional[Dict[str, Any]]:
        """返回 (normalized_dict, source) 或 None。source 为 direct / cdp。"""
        if not cid or typ not in INTERNAL_ENDPOINTS:
            return None

        use_direct = (typ not in self._direct_blocked_types) and (
            self.no_browser or not (typ == "article" and self.article_prefer_browser)
        )

        if use_direct:
            raw = self._direct_fetch(typ, cid)
            norm = normalize_content(typ, raw) if raw else None
            if norm:
                norm["_source"] = "direct"
                return norm

        if not self.no_browser and not self._cdp_blocked and self.browser is not None:
            raw = self.browser.fetch(typ, cid)
            if raw:
                self._cdp_consec_fails = 0
                norm = normalize_content(typ, raw)
                if norm:
                    norm["_source"] = "cdp"
                    return norm
            else:
                self._cdp_consec_fails += 1
                if self._cdp_consec_fails >= self.cdp_fail_threshold:
                    self._cdp_blocked = True

        return None
