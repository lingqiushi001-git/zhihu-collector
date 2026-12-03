"""跨平台配置加载与路径解析。

设计原则：
- 运行态（状态文件、待办队列、锁文件、浏览器登录态）默认存放在本机用户目录 `~/.zhihu-sync/`，
  避免放进 OneDrive 等同步盘引起跨设备写冲突。
- 交付物（图文类、视频类、收藏记录、链接表格）存放在显式配置的 `output_dir`。
- 收藏夹筛选由用户配置，默认路径按当前环境解析。
"""
import json
import math
import os
import platform
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, List, Optional


DEFAULT_HOME_DIR = Path.home() / ".zhihu-sync"


class ConfigError(ValueError):
    pass


def _parse_str(val: Any, field: str, default: str = "") -> str:
    if val is None:
        return default
    if not isinstance(val, str):
        raise ConfigError(f"配置项 {field} 必须为字符串")
    return val


def _parse_bool(val, field):
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        val = val.strip().lower()
        if val in ("true", "1", "yes"):
            return True
        if val in ("false", "0", "no"):
            return False
    raise ConfigError(f"{field} 必须是布尔值")


def _parse_int(val, field, min_val=None):
    if isinstance(val, bool):
        raise ConfigError(f"{field} 必须是整数")
    try:
        result = int(val)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ConfigError(f"{field} 必须是整数") from exc
    if isinstance(val, float) and result != val:
        raise ConfigError(f"{field} 必须是整数")
    if min_val is not None and result < min_val:
        raise ConfigError(f"{field} 必须大于或等于 {min_val}")
    return result


def _parse_float(val, field, min_val=None):
    if isinstance(val, bool):
        raise ConfigError(f"{field} 必须是有限数值")
    try:
        result = float(val)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ConfigError(f"{field} 必须是有限数值") from exc
    if not math.isfinite(result):
        raise ConfigError(f"{field} 必须是有限数值")
    if min_val is not None and result < min_val:
        raise ConfigError(f"{field} 必须大于或等于 {min_val}")
    return result


def detect_browser_path(preferred: str = "") -> Optional[str]:
    """按当前操作系统探测可用的 Chromium 内核浏览器（Edge / Chrome）。"""
    if preferred and Path(preferred).exists():
        return preferred

    system = platform.system()
    candidates: List[str] = []
    if system == "Windows":
        local_app = os.environ.get("LOCALAPPDATA", "")
        prog_x86 = os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")
        prog = os.environ.get("PROGRAMFILES", r"C:\Program Files")
        candidates = [
            os.path.join(prog_x86, "Microsoft", "Edge", "Application", "msedge.exe"),
            os.path.join(prog, "Microsoft", "Edge", "Application", "msedge.exe"),
            os.path.join(prog, "Google", "Chrome", "Application", "chrome.exe"),
            os.path.join(prog_x86, "Google", "Chrome", "Application", "chrome.exe"),
            os.path.join(local_app, "Google", "Chrome", "Application", "chrome.exe"),
        ]
    elif system == "Darwin":
        candidates = [
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
        ]
    else:
        candidates = [
            "/usr/bin/microsoft-edge",
            "/usr/bin/google-chrome",
            "/usr/bin/chromium",
            "/usr/bin/chromium-browser",
        ]

    for c in candidates:
        if c and Path(c).exists():
            return c
    return None


@dataclass
class SyncConfig:
    output_dir: Path
    state_dir: Path
    browser_profile_dir: Path
    browser_path: Optional[str] = None
    browser_port: int = 9228
    favlist_tokens: List[str] = field(default_factory=list)
    max_items_per_run: int = 30
    enum_gap_seconds: float = 0.6
    fetch_gap_seconds: float = 1.0
    article_prefer_browser: bool = True
    direct_fail_threshold: int = 3
    overlap_window_seconds: int = 60
    transport: str = "auto"  # auto | urllib | curl
    secret_env_var: str = "ZHIHU_ACCESS_SECRET"
    log_dir: Optional[Path] = None

    @property
    def articles_dir(self) -> Path:
        return self.output_dir / "图文类"

    @property
    def videos_dir(self) -> Path:
        return self.output_dir / "视频类"

    @property
    def tables_dir(self) -> Path:
        return self.output_dir / "链接表格"

    @property
    def record_file(self) -> Path:
        return self.output_dir / "知乎收藏记录.md"

    @property
    def state_file(self) -> Path:
        return self.state_dir / "sync_state.json"

    @property
    def lock_file(self) -> Path:
        return self.state_dir / "zhihu_sync.lock"

    @property
    def index_csv(self) -> Path:
        return self.state_dir / "zhihu_index.csv"

    @property
    def index_json(self) -> Path:
        return self.state_dir / "zhihu_index.json"

    @property
    def groups_md(self) -> Path:
        return self.state_dir / "zhihu_groups.md"

    @property
    def xlsx_file(self) -> Path:
        return self.tables_dir / "知乎收藏链接表格.xlsx"

    def ensure_dirs(self) -> None:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.articles_dir.mkdir(parents=True, exist_ok=True)
        self.videos_dir.mkdir(parents=True, exist_ok=True)
        self.tables_dir.mkdir(parents=True, exist_ok=True)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.ensure_log_dir()

    def ensure_log_dir(self) -> None:
        if self.log_dir is not None:
            try:
                self.log_dir.mkdir(parents=True, exist_ok=True)
            except (OSError, ValueError):
                # 日志目录不可用时，保留主命令的执行结果。
                pass


def load_config(
    config_path: Optional[str] = None,
    output_dir_override: Optional[str] = None,
    state_dir_override: Optional[str] = None,
    log_dir_override: Optional[str] = None,
) -> SyncConfig:
    """加载配置：命令行覆盖 > 指定配置文件 > ~/.zhihu-sync/config.json > 默认值。"""
    raw = {}
    chosen_path: Optional[Path] = None
    try:
        if config_path:
            chosen_path = Path(config_path).expanduser()
        elif (DEFAULT_HOME_DIR / "config.json").exists():
            chosen_path = DEFAULT_HOME_DIR / "config.json"
        if chosen_path and chosen_path.exists():
            with chosen_path.open(encoding="utf-8") as f:
                raw = json.load(f)
    except (json.JSONDecodeError, UnicodeError) as exc:
        raise ConfigError(f"配置文件不是有效的 JSON（{chosen_path}）") from exc
    except OSError as exc:
        raise ConfigError(f"无法读取配置文件（{chosen_path}）: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError("配置文件的 JSON 根节点必须是对象")

    transport = raw.get("transport", "auto")
    if transport not in ("auto", "urllib", "curl"):
        raise ConfigError("transport 必须是 auto、urllib 或 curl")
    tokens = raw.get("favlist_tokens")
    if tokens is None:
        tokens = []
    if not isinstance(tokens, list) or not all(isinstance(token, str) for token in tokens):
        raise ConfigError("favlist_tokens 必须是字符串列表")

    base_dir = chosen_path.parent if chosen_path else Path.cwd()

    def _resolve_path(val: str, default_path: Path) -> Path:
        if not val:
            return default_path
        p = Path(val).expanduser()
        return p if p.is_absolute() else (base_dir / p).resolve()

    output_value = _parse_str(raw.get("output_dir"), "output_dir")
    state_value = _parse_str(raw.get("state_dir"), "state_dir")
    profile_value = _parse_str(raw.get("browser_profile_dir"), "browser_profile_dir")
    log_value = _parse_str(raw.get("log_dir"), "log_dir")
    browser_path = _parse_str(raw.get("browser_path"), "browser_path")
    secret_env_var = _parse_str(raw.get("secret_env_var"), "secret_env_var", "ZHIHU_ACCESS_SECRET")

    out_dir = _resolve_path(output_dir_override or output_value, Path.cwd() / "zhihu_output")
    st_dir = _resolve_path(state_dir_override or state_value, DEFAULT_HOME_DIR / "state")
    prof_dir = _resolve_path(profile_value, DEFAULT_HOME_DIR / "browser_profile")
    if log_dir_override is not None:
        log_value = log_dir_override
    log_dir = None
    if log_value:
        # 拼接路径时不访问日志目录，目录不可用也不会妨碍加载配置。
        log_dir = Path(os.path.abspath(base_dir / Path(log_value).expanduser()))
    br_path = detect_browser_path(browser_path)

    return SyncConfig(
        output_dir=out_dir,
        state_dir=st_dir,
        browser_profile_dir=prof_dir,
        browser_path=br_path,
        browser_port=_parse_int(raw.get("browser_port", 9228), "browser_port", min_val=1),
        favlist_tokens=tokens,
        max_items_per_run=_parse_int(raw.get("max_items_per_run", 30), "max_items_per_run", min_val=0),
        enum_gap_seconds=_parse_float(raw.get("enum_gap_seconds", 0.6), "enum_gap_seconds", min_val=0),
        fetch_gap_seconds=_parse_float(raw.get("fetch_gap_seconds", 1.0), "fetch_gap_seconds", min_val=0),
        article_prefer_browser=_parse_bool(raw.get("article_prefer_browser", True), "article_prefer_browser"),
        direct_fail_threshold=_parse_int(raw.get("direct_fail_threshold", 3), "direct_fail_threshold", min_val=1),
        overlap_window_seconds=_parse_int(raw.get("overlap_window_seconds", 60), "overlap_window_seconds", min_val=0),
        transport=transport,
        secret_env_var=secret_env_var,
        log_dir=log_dir,
    )


def write_default_config(
    target_path: Path,
    output_dir: Optional[str] = None,
    state_dir: Optional[str] = None,
    log_dir: Optional[str] = None,
) -> Path:
    """生成初始配置文件（脱敏，不含任何密钥或个人 ID）。"""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    resolved_state = Path(state_dir).expanduser().resolve() if state_dir else (DEFAULT_HOME_DIR / "state")
    resolved_prof = (resolved_state.parent / "browser_profile") if state_dir else (DEFAULT_HOME_DIR / "browser_profile")
    payload = {
        "output_dir": output_dir or str((Path.cwd() / "zhihu_output").resolve()),
        "log_dir": log_dir or "",
        "state_dir": str(resolved_state),
        "browser_profile_dir": str(resolved_prof),
        "browser_path": detect_browser_path() or "",
        "browser_port": 9228,
        "favlist_tokens": [],
        "max_items_per_run": 30,
        "enum_gap_seconds": 0.6,
        "fetch_gap_seconds": 1.0,
        "article_prefer_browser": True,
        "direct_fail_threshold": 3,
        "overlap_window_seconds": 60,
        "transport": "auto",
        "secret_env_var": "ZHIHU_ACCESS_SECRET",
    }
    with open(target_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    return target_path
