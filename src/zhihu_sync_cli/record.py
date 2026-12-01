"""知乎收藏主记录（知乎收藏记录.md）增量写入器。"""
import datetime
import re
from pathlib import Path
from typing import Any, Dict, List, Tuple

from .lock import atomic_write_text
from .markdown import TYPE_CN, h2t, norm_key, parse_url


def _ts_str(ts: Any) -> str:
    if not ts:
        return "未知时间"
    try:
        return datetime.datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(ts)


def _format_entry(item: Dict[str, Any]) -> Tuple[int, str]:
    url = str(item.get("url") or "")
    title = h2t(str(item.get("title") or "")) or "无标题"
    author = str(item.get("author") or "匿名用户").strip() or "匿名用户"
    fav_ts = int(item.get("fav_ts") or 0)
    fav_str = _ts_str(fav_ts)
    typ = str(item.get("type") or parse_url(url)[0] or "未知").lower()
    type_cn = TYPE_CN.get(typ, typ)
    coll = str(item.get("collection") or "默认收藏夹")

    blk = (
        f"### {fav_str} {title}\n"
        f"- 链接：{url}\n"
        f"- 作者：{author}\n"
        f"- 收藏时间：{fav_str}\n"
        f"- 类型：{type_cn}\n"
        f"- 收藏夹：{coll}\n"
    )
    summary = h2t(str(item.get("summary") or "")).strip()
    if summary:
        if len(summary) > 200:
            summary = summary[:200] + "……"
        blk += f"- 官方摘要：{summary}\n"
    return fav_ts, blk


def append_records(record_path: Path, items: List[Dict[str, Any]]) -> Dict[str, Any]:
    """将新发现条目去重后原子追加到主记录文件。"""
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if record_path.exists():
        text = record_path.read_text(encoding="utf-8", errors="replace")
        idx = text.find("## 收藏明细")
        entries_text = text[idx + len("## 收藏明细") :].lstrip("\r\n") if idx >= 0 else ""
        exist_urls = {norm_key(u) for u in re.findall(r"- 链接：(\S+)", text)}
        m_first = re.search(r"首次同步[：:]\s*(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", text)
        first_run = m_first.group(1) if m_first else now_str
        m_cnt = re.search(r"累计收藏数[：:]\s*(\d+)", text)
        total = int(m_cnt.group(1)) if m_cnt else len(exist_urls)
        m_cp = re.search(r"上次同步定位[：:]\s*(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", text)
        last_cp = m_cp.group(1) if m_cp else now_str
    else:
        entries_text = ""
        exist_urls = set()
        first_run = now_str
        total = 0
        last_cp = now_str

    new_blocks: List[Tuple[int, str]] = []
    max_ts = 0
    for it in items:
        url = str(it.get("url") or "")
        k = norm_key(url)
        if not url or not k or k in exist_urls:
            continue
        exist_urls.add(k)
        ts, blk = _format_entry(it)
        new_blocks.append((ts, blk))
        if ts > max_ts:
            max_ts = ts

    if new_blocks:
        new_blocks.sort(key=lambda x: x[0])
        appended = "".join(b for _, b in new_blocks)
        if entries_text and not entries_text.endswith("\n"):
            entries_text += "\n"
        entries_text += appended
        total += len(new_blocks)
        if max_ts > 0:
            last_cp = _ts_str(max_ts)

    header = (
        "# 知乎收藏记录\n\n"
        f"- 累计收藏数：{total}\n"
        f"- 上次同步定位：{last_cp}\n"
        f"- 首次同步：{first_run}\n\n"
        "## 收藏明细\n\n"
    )
    atomic_write_text(record_path, header + entries_text)
    return {"added_to_record": len(new_blocks), "total_record": total}
