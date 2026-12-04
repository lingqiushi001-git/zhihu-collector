"""URL 解析、HTML→Markdown 转换、统一 YAML frontmatter 读写。"""
import datetime
import html
import re
import urllib.parse
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .lock import atomic_write_text

TYPE_CN = {
    "answer": "回答",
    "article": "文章",
    "pin": "想法",
    "zvideo": "视频",
    "question": "问题",
}

VALID_TYPES = set(TYPE_CN.keys())

URL_PATTERNS = [
    ("answer", re.compile(r"/question/(\d+)/answer/(\d+)")),
    ("answer", re.compile(r"/answer/(\d+)")),
    ("article", re.compile(r"zhuanlan\.zhihu\.com/p/(\d+)")),
    ("article", re.compile(r"/p/(\d+)")),
    ("pin", re.compile(r"/pin/(\d+)")),
    ("zvideo", re.compile(r"/zvideo/(\d+)")),
    ("question", re.compile(r"/question/(\d+)/?$")),
]
IMMERSION_RE = re.compile(r"/video/immersion/feed/(\d+)")

ILLEGAL_FILENAME_RE = re.compile(r'[\\/:*?"<>|\r\n\t]')
RESERVED_WIN_NAMES = (
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)

KNOWN_FM_ORDER = [
    "title",
    "type",
    "type_en",
    "author",
    "author_token",
    "question",
    "question_id",
    "question_url",
    "fav_date",
    "url",
    "content_id",
    "collection",
    "collections",
    "source",
    "full_text",
    "content_type",
    "status",
    "upgrade_skip",
    "skip_reason",
    "video_duration",
    "video_play_count",
    "video_cover",
    "voteup",
    "tags",
]


def parse_url(url: str) -> Tuple[Optional[str], Optional[str]]:
    """从知乎 URL 提取 (type, id)。"""
    u = (url or "").strip()
    if not u:
        return None, None
    m = IMMERSION_RE.search(u)
    if m:
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(u).query)
        ot = (qs.get("object_type") or ["zvideo"])[0].lower()
        return (ot if ot in VALID_TYPES else "zvideo"), m.group(1)
    for typ, pat in URL_PATTERNS:
        m = pat.search(u)
        if m:
            return typ, m.groups()[-1]
    return None, None


def norm_key(url: str) -> str:
    """将 URL 归一化为稳定内容键 `type:id`。"""
    t, cid = parse_url(url)
    return f"{t}:{cid}" if t and cid else (url or "").strip().rstrip("/")


def h2t(s: str) -> str:
    if not s:
        return ""
    return html.unescape(re.sub(r"<[^>]+>", "", s)).strip()


class _SimpleHTMLToMD(HTMLParser):
    """零依赖兜底 HTML→Markdown 转换器（当未安装 html2text 时启用）。"""

    def __init__(self):
        super().__init__()
        self.parts: List[str] = []
        self._href: Optional[str] = None

    def handle_starttag(self, tag, attrs):
        attr_map = dict(attrs)
        if tag in ("p", "div", "section", "blockquote"):
            self.parts.append("\n\n")
        elif tag == "br":
            self.parts.append("\n")
        elif tag in ("h1", "h2", "h3", "h4"):
            lvl = int(tag[1])
            self.parts.append("\n\n" + "#" * lvl + " ")
        elif tag == "li":
            self.parts.append("\n- ")
        elif tag == "img":
            src = attr_map.get("src") or ""
            alt = attr_map.get("alt") or ""
            if src:
                self.parts.append(f"\n![{alt}]({src})\n")
        elif tag == "a":
            self._href = attr_map.get("href")
            if self._href:
                self.parts.append("[")

    def handle_endtag(self, tag):
        if tag == "a" and self._href:
            self.parts.append(f"]({self._href})")
            self._href = None
        elif tag in ("h1", "h2", "h3", "h4", "p"):
            self.parts.append("\n")

    def handle_data(self, data):
        self.parts.append(data)

    def get_markdown(self) -> str:
        raw = "".join(self.parts)
        return re.sub(r"\n{3,}", "\n\n", raw).strip()


def fix_imgs(h: str) -> str:
    """用懒加载地址替换图片的占位 src，保留其余属性。"""
    img_tag = re.compile(r"""(<img)(?=[\s/>])((?:[^"'>]|"[^"]*"|'[^']*')*)>""", re.IGNORECASE)
    attr = re.compile(
        r"""\s+([^\s=/>]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+)))?"""
    )
    scheme = re.compile(r"^[a-z][a-z0-9+.-]*:", re.IGNORECASE | re.ASCII)

    def replace_src(match: re.Match) -> str:
        raw_attrs = match.group(2)
        attrs = list(attr.finditer(raw_attrs))
        values = {}
        for item in attrs:
            name, double_quoted, single_quoted, unquoted = item.groups()
            values.setdefault(name.lower(), (double_quoted or single_quoted or unquoted or "").strip())

        for name in ("data-original", "data-actualsrc", "data-src"):
            url = values.get(name, "")
            # 按 HTML 解码和 URL 解析后的形式检查协议，保留原属性值。
            checked = re.sub(r"[\t\r\n]", "", html.unescape(url))
            checked = re.sub(r"^[\x00-\x20]+", "", checked).lower()
            if checked and (checked.startswith(("http://", "https://", "data:", "//")) or not scheme.match(checked)):
                break
        else:
            return match.group()

        for item in reversed(attrs):
            if item.group(1).lower() == "src":
                raw_attrs = raw_attrs[:item.start()] + raw_attrs[item.end():]
        url = url.replace('"', "&quot;")
        return f'{match.group(1)} src="{url}"{raw_attrs}>'

    return img_tag.sub(replace_src, h)


def html_to_md(h: str) -> str:
    if not h:
        return ""
    h = fix_imgs(h)
    try:
        import html2text

        conv = html2text.HTML2Text()
        conv.body_width = 0
        conv.ignore_links = False
        conv.ignore_images = False
        conv.unicode_snob = True
        conv.protect_links = True
        return conv.handle(h).strip()
    except ImportError:
        parser = _SimpleHTMLToMD()
        parser.feed(h)
        parser.close()
        return parser.get_markdown()
    except Exception:
        return h2t(h)


def sanitize_filename(s: str, maxlen: int = 60) -> str:
    s = h2t(s)
    s = re.sub(r"[\x00-\x1f\x7f]", "", s)
    s = re.sub(ILLEGAL_FILENAME_RE, " ", s)
    s = s.replace("-", "﹣")
    s = re.sub(r"\s+", " ", s).strip(" .")
    if len(s) > maxlen:
        s = s[:maxlen].rstrip(" .") + "…"
    if s.upper() in RESERVED_WIN_NAMES:
        s = "_" + s
    return s or "无标题"


def ts_to_date(ts: Any) -> str:
    if not ts:
        return "未知日期"
    try:
        return datetime.datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d")
    except Exception:
        return str(ts)[:10] or "未知日期"


def build_stem(title: str, typ: str, author: str, fav_date: str) -> str:
    tcn = TYPE_CN.get(typ, typ or "未知")
    return f"{sanitize_filename(title, 60)}-{tcn}-{sanitize_filename(author, 20)}-{fav_date}"


def _yaml_quote(v: Any) -> str:
    s = "" if v is None else str(v)
    s = s.replace("\\", "\\\\").replace('"', '\\"')
    s = s.replace("\r", " ").replace("\n", " ").strip()
    return f'"{s}"'


def _yaml_unquote(raw: str) -> str:
    v = raw.strip()
    if len(v) >= 2 and v.startswith('"') and v.endswith('"'):
        inner = v[1:-1]
        # 必须先反转义引号，再反转义反斜杠的顺序需使用占位/正则单遍解析
        out = []
        i = 0
        while i < len(inner):
            ch = inner[i]
            if ch == "\\" and i + 1 < len(inner):
                nxt = inner[i + 1]
                if nxt in ('"', "\\"):
                    out.append(nxt)
                    i += 2
                    continue
            out.append(ch)
            i += 1
        return "".join(out)
    return v


def _split_yaml_list(raw: str) -> List[str]:
    """安全拆分单行 YAML 列表 `[...]`，支持元素内部含逗号和转义引号。"""
    s = raw.strip()
    if not (s.startswith("[") and s.endswith("]")):
        return []
    inner = s[1:-1].strip()
    if not inner:
        return []
    items: List[str] = []
    buf: List[str] = []
    in_quote = False
    i = 0
    while i < len(inner):
        ch = inner[i]
        if ch == "\\" and in_quote and i + 1 < len(inner):
            buf.append(ch)
            buf.append(inner[i + 1])
            i += 2
            continue
        if ch == '"':
            in_quote = not in_quote
            buf.append(ch)
        elif ch == "," and not in_quote:
            items.append(_yaml_unquote("".join(buf)))
            buf = []
        else:
            buf.append(ch)
        i += 1
    if buf:
        items.append(_yaml_unquote("".join(buf)))
    return [x for x in items if x != ""]


def parse_frontmatter(text: str) -> Optional[Dict[str, Any]]:
    """统一读取完整 frontmatter（直到结束界线 `---`），支持反转义与列表。"""
    if not text.startswith("---"):
        return None
    m_end = re.search(r"\r?\n---\s*(?:\r?\n|$)", text[3:])
    if not m_end:
        return None
    block = text[3 : 3 + m_end.start()]
    out: Dict[str, Any] = {}
    for line in block.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        m = re.match(r"^([A-Za-z_][\w]*):\s*(.*)$", s)
        if not m:
            continue
        k, v = m.group(1), m.group(2).strip()
        if v.startswith("[") and v.endswith("]"):
            out[k] = _split_yaml_list(v)
        elif v in ("true", "false"):
            out[k] = v == "true"
        else:
            out[k] = _yaml_unquote(v)
    return out


def read_frontmatter_from_file(path: Path, max_lines: int = 1000) -> Optional[Dict[str, Any]]:
    """流式读取 frontmatter，行数上限包含起止分隔符。"""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            first = f.readline()
            if not first.startswith("---"):
                return None
            lines = [first]
            for line in f:
                lines.append(line)
                if len(lines) > max_lines:
                    return None
                if line.strip() == "---":
                    break
        return parse_frontmatter("".join(lines))
    except OSError:
        return None


def build_frontmatter(meta: Dict[str, Any]) -> str:
    """序列化 YAML frontmatter，保留未知字段，确保 ID 为字符串。"""
    tags = ["知乎收藏"]
    if meta.get("type"):
        tags.append(f"类型/{meta['type']}")
    if meta.get("author") and meta["author"] not in ("匿名用户", "知乎用户"):
        tags.append(f"作者/{meta['author']}")
    if meta.get("fav_date") and len(str(meta["fav_date"])) >= 7:
        tags.append(f"收藏年月/{str(meta['fav_date'])[:7]}")
    if meta.get("content_type") == "video":
        tags.append("形态/视频")
    if meta.get("status") == "deleted":
        tags.append("状态/已删除")

    data = dict(meta)
    data.setdefault("source", "知乎")
    data["tags"] = tags

    lines = ["---"]
    written_keys = set()

    def _emit(k: str, v: Any) -> None:
        if v is None:
            return
        if isinstance(v, bool):
            lines.append(f"{k}: {'true' if v else 'false'}")
        elif isinstance(v, list):
            lines.append(f"{k}: [" + ", ".join(_yaml_quote(x) for x in v) + "]")
        else:
            # 可选扩展空串不输出，基础字段允许空串保持结构稳定
            if v == "" and k in (
                "content_type",
                "status",
                "upgrade_skip",
                "skip_reason",
                "video_duration",
                "video_play_count",
                "video_cover",
                "voteup",
            ):
                return
            lines.append(f"{k}: {_yaml_quote(str(v))}")
        written_keys.add(k)

    for key in KNOWN_FM_ORDER:
        if key in data:
            _emit(key, data[key])
    for key, val in data.items():
        if key not in written_keys:
            _emit(key, val)

    lines.append("---")
    return "\n".join(lines) + "\n\n"


def write_markdown_archive(
    target_dir: Path,
    stem: str,
    meta: Dict[str, Any],
    body: str,
    summary_only: bool = False,
    path_override: Optional[Path] = None,
) -> Tuple[Path, int]:
    """原子写入单篇 Markdown 归档文件，返回 (path, byte_size)。"""
    target_dir.mkdir(parents=True, exist_ok=True)
    if path_override is not None:
        path = Path(path_override)
    else:
        path = target_dir / f"{stem}.md"
        idx = 1
        while path.exists():
            idx += 1
            path = target_dir / f"{stem}({idx}).md"

    title = str(meta.get("title") or "无标题")
    tcn = str(meta.get("type") or "未知")
    author = str(meta.get("author") or "匿名用户")
    fav_date = str(meta.get("fav_date") or "未知日期")
    url = str(meta.get("url") or "")
    collections = meta.get("collections") or (
        [meta["collection"]] if meta.get("collection") else []
    )
    coll_display = "、".join(collections) if collections else "默认收藏夹"

    parts = [build_frontmatter(meta)]
    parts.append(f"# {title}\n")
    parts.append(f"> **类型**：{tcn}  ｜ **作者**：{author}  ｜ **收藏于**：{fav_date}  \n")
    if url:
        parts.append(f"> **原文链接**：{url}  \n")
    parts.append(f"> **来源收藏夹**：{coll_display}\n")
    if summary_only:
        parts.append("> **说明**：本文件为开放平台摘要版，非完整正文\n")
    parts.append("\n---\n\n")
    parts.append((body or "（无正文内容）") + "\n")

    content = "".join(parts)
    atomic_write_text(path, content)
    return path, len(content.encode("utf-8"))
