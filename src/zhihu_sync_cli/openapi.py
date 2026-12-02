"""知乎开放平台官方 API 客户端。

安全与协议约定：
- Access Secret 从进程环境或 Windows 用户级环境读取，客户端不保存密钥，也不通过命令行传递。
- 若启用 curl 传输兜底，通过 stdin (`curl -K -`) 传递 Authorization 头，避免进程命令行泄露。
- 每次重试动态刷新 `X-Request-Timestamp`。
- 收藏夹列表与内容分页均做结构校验；严格以「结构合法且 Items 为空」作为分页终止条件。
"""
import json
import os
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple


OPEN_BASE = "https://developer.zhihu.com"
PAGE_LIMIT = 50
MAX_OFFSET = 20000
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0 Safari/537.36"
)

# 绕过可能失效的本地代理环境变量
_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class OpenAPIError(Exception):
    """知乎开放平台接口异常。"""


def _read_windows_user_env(env_var: str) -> Optional[str]:
    if os.name != "nt":
        return None
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_READ) as key:
            value, _ = winreg.QueryValueEx(key, env_var)
        return (value.strip() or None) if isinstance(value, str) else None
    except Exception:
        return None


def load_secret(env_var: str = "ZHIHU_ACCESS_SECRET") -> Optional[str]:
    value = os.environ.get(env_var, "").strip()
    if value:
        return value
    if os.name == "nt":
        return _read_windows_user_env(env_var)
    return None


def _curl_config_value(value: str) -> str:
    """为 curl 配置格式生成一个双引号包裹的值。"""
    if any(char in value for char in ("\r", "\n", "\0")):
        raise OpenAPIError("curl 请求参数含有无效的控制字符")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


class ZhihuOpenClient:
    """开放平台只读客户端。"""

    def __init__(self, secret: str, transport: str = "auto", ua: str = DEFAULT_UA):
        if not secret:
            raise ValueError("secret 不能为空")
        self._secret = secret
        self._transport = transport  # auto | urllib | curl
        self._ua = ua
        self._urllib_usable = transport != "curl"

    def _curl_get(self, url: str, timeout: int = 30, retries: int = 5) -> str:
        """通过 stdin (`curl -K -`) 安全传递 header 并执行 GET。"""
        url_option = _curl_config_value(url)
        ua_option = _curl_config_value(self._ua)
        auth_option = _curl_config_value(f"Authorization: Bearer {self._secret}")
        last_err = ""
        for attempt in range(retries):
            ts = str(int(time.time()))
            # 使用 -K - 通过 stdin 传入敏感头与 URL，避免泄露到进程参数
            cfg_lines = [
                f"url = {url_option}",
                f"user-agent = {ua_option}",
                f"header = {auth_option}",
                "header = " + _curl_config_value(f"X-Request-Timestamp: {ts}"),
                'header = "Content-Type: application/json"',
                f"max-time = {timeout}",
                "silent",
                "show-error",
                'write-out = "\\n__ZH_HTTP__%{http_code}"',
            ]
            cfg_text = "\n".join(cfg_lines) + "\n"
            try:
                proc = subprocess.run(
                    ["curl", "-q", "-K", "-"],
                    input=cfg_text,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout + 10,
                )
            except Exception as exc:
                last_err = f"curl 启动失败: {exc}"
                time.sleep(min(2 * (attempt + 1), 8))
                continue

            raw = proc.stdout or ""
            if "__ZH_HTTP__" in raw:
                body, _, code = raw.rpartition("__ZH_HTTP__")
                code = code.strip()
            else:
                body, code = raw, "000"

            if code.startswith("2"):
                return body
            last_err = f"rc={proc.returncode} code={code} err={(proc.stderr or '')[:200]}"
            if code == "000" or proc.returncode != 0 or code in ("429", "502", "503", "504"):
                time.sleep(min(2 * (attempt + 1), 10))
                continue
            raise OpenAPIError(f"HTTP {code}: {body[:400]}")
        raise OpenAPIError(f"curl 网络错误（重试耗尽）: {last_err}")

    def _urllib_get(self, url: str, timeout: int = 30, retries: int = 3) -> str:
        for attempt in range(retries):
            req = urllib.request.Request(url, method="GET")
            req.add_header("Authorization", f"Bearer {self._secret}")
            req.add_header("X-Request-Timestamp", str(int(time.time())))
            req.add_header("Content-Type", "application/json")
            req.add_header("User-Agent", self._ua)
            last_attempt = attempt + 1 == retries
            try:
                with _DIRECT_OPENER.open(req, timeout=timeout) as resp:
                    return resp.read().decode("utf-8", "replace")
            except urllib.error.HTTPError as exc:
                with exc:
                    if last_attempt or exc.code not in (429, 502, 503, 504):
                        detail = exc.read().decode("utf-8", "replace")[:400]
                        raise OpenAPIError(f"HTTP {exc.code}: {detail}") from None
            except (urllib.error.URLError, TimeoutError, OSError):
                if last_attempt:
                    raise
            time.sleep(min(2 * (attempt + 1), 10))
        raise OpenAPIError("urllib 请求至少需要一次尝试")

    def get(self, path: str, params: Optional[Dict[str, Any]] = None, timeout: int = 30) -> Dict[str, Any]:
        qs = urllib.parse.urlencode(params or {})
        url = f"{OPEN_BASE}{path}?{qs}" if qs else f"{OPEN_BASE}{path}"

        body: Optional[str] = None
        if self._transport != "curl" and self._urllib_usable:
            try:
                body = self._urllib_get(url, timeout=timeout)
            except OpenAPIError:
                raise
            except Exception:
                if self._transport == "urllib":
                    raise
                self._urllib_usable = False

        if body is None:
            body = self._curl_get(url, timeout=timeout)

        try:
            payload = json.loads(body)
        except Exception:
            raise OpenAPIError(f"响应非 JSON: {body[:300]}") from None

        if not isinstance(payload, dict):
            raise OpenAPIError(f"响应格式异常，期望 dict，实际 {type(payload).__name__}")

        code = payload.get("Code", payload.get("code"))
        if code not in (0, None):
            msg = payload.get("Message") or payload.get("message") or ""
            hint = {
                10001: "参数错误",
                20001: "鉴权失败：Access Secret 无效或过期",
                30001: "频率限制：请降低调用频率",
                30002: "配额限制：今日额度已用尽",
                90001: "知乎内部错误",
            }.get(code, "")
            raise OpenAPIError(f"Code={code} {msg} {hint}".strip())

        data = payload.get("Data", payload.get("data"))
        if not isinstance(data, dict):
            raise OpenAPIError("响应缺少有效的 Data 对象")
        return data

    def list_favlists(self, gap: float = 0.4) -> List[Dict[str, Any]]:
        """分页获取全部收藏夹列表。"""
        favlists: List[Dict[str, Any]] = []
        seen_tokens = set()
        offset = 0
        while offset < MAX_OFFSET:
            data = self.get("/api/v1/user/favlists", {"Offset": offset, "Limit": PAGE_LIMIT})
            if "Items" not in data:
                raise OpenAPIError("favlists 响应缺少 Items 字段")
            batch = data.get("Items")
            if batch is None:
                batch = []
            if not isinstance(batch, list):
                raise OpenAPIError("favlists Items 字段非列表")
            if not batch:
                break
            added = 0
            for fl in batch:
                tok = str(fl.get("UrlToken") or "").strip()
                if tok and tok not in seen_tokens:
                    seen_tokens.add(tok)
                    favlists.append(fl)
                    added += 1
            if added == 0:
                # 防止接口不支持 Offset 导致死循环
                break
            if len(batch) < PAGE_LIMIT and offset == 0:
                # 若首屏远小于 Limit 且无更多页，再试一页确认或直接继续；为稳妥按 offset 递增并在 added==0 时退出
                pass
            offset += PAGE_LIMIT
            time.sleep(gap)
        return favlists

    def fetch_favlist_contents(
        self,
        token: str,
        gap: float = 0.6,
        max_offset: int = MAX_OFFSET,
    ) -> Tuple[List[Dict[str, Any]], bool]:
        """分页拉取单个收藏夹内容。

        返回 (items, complete):
        - 仅当结构合法且遇到空页时 complete=True。
        - 若命中 max_offset 安全阀或出现连续重复页，complete=False（调用方不应推进完成水位）。
        """
        items: List[Dict[str, Any]] = []
        seen_keys = set()
        offset = 0
        complete = False

        while offset < max_offset:
            data = self.get(
                "/api/v1/user/favlist_contents",
                {"FavlistUrlToken": token, "Offset": offset, "Limit": PAGE_LIMIT},
            )
            if "Items" not in data:
                raise OpenAPIError(f"收藏夹 {token} offset={offset} 缺少 Items 字段")
            batch = data.get("Items")
            if batch is None:
                batch = []
            if not isinstance(batch, list):
                raise OpenAPIError(f"收藏夹 {token} offset={offset} Items 非列表")
            if not batch:
                complete = True
                break

            fresh = 0
            for it in batch:
                url = (it.get("Url") or "").strip()
                k = url or json.dumps(it, sort_keys=True, ensure_ascii=False)[:200]
                if k not in seen_keys:
                    seen_keys.add(k)
                    items.append(it)
                    fresh += 1
            if fresh == 0:
                # 连续重复页，防止死循环；标记未完整结束
                complete = False
                break

            offset += PAGE_LIMIT
            time.sleep(gap)

        return items, complete
