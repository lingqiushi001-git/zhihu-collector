"""全库索引重建：递归扫描 Markdown frontmatter，生成 CSV / JSON / 分组报告 / 可选 XLSX。"""
import csv
import re
import tempfile
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List

from .config import SyncConfig
from .lock import atomic_replace, atomic_write_json, atomic_write_text
from .markdown import read_frontmatter_from_file

FIELDS = [
    "file",
    "title",
    "question",
    "question_id",
    "question_url",
    "type",
    "type_en",
    "author",
    "author_token",
    "fav_date",
    "url",
    "content_id",
    "collection",
    "full_text",
    "size",
]

IGNORED_AUTHORS = {"", "匿名用户", "知乎用户"}
_ILLEGAL_XLSX_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _csv_safe(val: Any) -> str:
    """防止表格工具把 `=`, `+`, `-`, `@` 开头的标题/作者当成公式执行。"""
    s = str(val or "")
    if s and s[0] in ("=", "+", "-", "@"):
        return "'" + s
    return s


def _xlsx_safe(val: Any) -> Any:
    if not isinstance(val, str):
        return val
    s = _ILLEGAL_XLSX_RE.sub("", val)
    if s and s[0] in ("=", "+", "-", "@"):
        return "'" + s
    return s


def build_index(cfg: SyncConfig) -> Dict[str, Any]:
    cfg.ensure_dirs()
    scan_dirs = [cfg.articles_dir, cfg.videos_dir]
    md_files: List[Path] = []
    for d in scan_dirs:
        if d.is_dir():
            md_files.extend(sorted(d.rglob("*.md")))

    rows: List[Dict[str, Any]] = []
    missing: List[str] = []
    for p in md_files:
        fm = read_frontmatter_from_file(p)
        if not fm:
            missing.append(p.name)
            continue
        colls = fm.get("collections")
        coll_str = "、".join(colls) if isinstance(colls, list) and colls else str(fm.get("collection") or "")
        rows.append(
            {
                "file": p.relative_to(cfg.output_dir).as_posix(),
                "title": str(fm.get("title") or ""),
                "question": str(fm.get("question") or fm.get("title") or ""),
                "question_id": str(fm.get("question_id") or ""),
                "question_url": str(fm.get("question_url") or ""),
                "type": str(fm.get("type") or ""),
                "type_en": str(fm.get("type_en") or ""),
                "author": str(fm.get("author") or ""),
                "author_token": str(fm.get("author_token") or ""),
                "fav_date": str(fm.get("fav_date") or ""),
                "url": str(fm.get("url") or ""),
                "content_id": str(fm.get("content_id") or ""),
                "collection": coll_str,
                "full_text": bool(fm.get("full_text", True)),
                "size": p.stat().st_size,
            }
        )

    # 1. CSV（原子写）
    import io

    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=FIELDS)
    writer.writeheader()
    for r in rows:
        safe_row = {k: (_csv_safe(v) if k in ("title", "question", "author", "collection") else v) for k, v in r.items()}
        writer.writerow(safe_row)
    atomic_write_text(cfg.index_csv, buf.getvalue(), encoding="utf-8-sig")

    # 2. JSON（原子写）
    atomic_write_json(cfg.index_json, {"total": len(rows), "items": rows}, indent=1)

    # 3. 可选 XLSX 交付表
    xlsx_ok = False
    xlsx_note = ""
    tmp_xlsx = None
    try:
        from openpyxl import Workbook
        from openpyxl.utils import get_column_letter

        wb = Workbook()
        ws = wb.active
        ws.title = "知乎收藏链接表格"
        ws.append(["标题", "链接", "作者", "收藏时间", "类型", "收藏夹"])
        for r in rows:
            ws.append(
                [
                    _xlsx_safe(r["title"]),
                    _xlsx_safe(r["url"]),
                    _xlsx_safe(r["author"]),
                    _xlsx_safe(r["fav_date"]),
                    _xlsx_safe(r["type"]),
                    _xlsx_safe(r["collection"]),
                ]
            )
        widths = [60, 55, 18, 20, 8, 20]
        for idx, w in enumerate(widths, 1):
            ws.column_dimensions[get_column_letter(idx)].width = w
        with tempfile.NamedTemporaryFile(
            prefix=".zhihu-index-", suffix=".xlsx.tmp", dir=cfg.tables_dir, delete=False
        ) as temp_file:
            tmp_xlsx = Path(temp_file.name)
        wb.save(tmp_xlsx)
        atomic_replace(tmp_xlsx, cfg.xlsx_file)
        xlsx_ok = True
    except ImportError:
        xlsx_note = "未安装 openpyxl，已跳过 .xlsx 生成（CSV/JSON 正常输出）"
    except Exception as exc:
        xlsx_note = f"xlsx 生成失败: {exc}"
    finally:
        if tmp_xlsx is not None:
            try:
                tmp_xlsx.unlink(missing_ok=True)
            except OSError as exc:
                xlsx_note += f"（临时文件清理失败: {exc}）"

    # 4. 分组报告（过滤无效作者聚类）
    by_q = defaultdict(list)
    for r in rows:
        if r["question_id"] or r["question"]:
            q_key = r["question_id"] or ("T:" + r["question"])
            by_q[q_key].append(r)
    multi_q = {k: v for k, v in by_q.items() if len(v) > 1}

    by_a = defaultdict(list)
    for r in rows:
        if r["author"] not in IGNORED_AUTHORS:
            a_key = r["author_token"] or ("N:" + r["author"])
            by_a[a_key].append(r)
    multi_a = {k: v for k, v in by_a.items() if len(v) > 1}

    type_cnt = Counter(r["type"] for r in rows)
    year_cnt = Counter((r["fav_date"] or "")[:4] for r in rows)
    answer_rows = [r for r in rows if r["type_en"] == "answer" or r["type"] == "回答"]
    ans_with_qid = sum(1 for r in answer_rows if r["question_id"])
    has_at = sum(1 for r in rows if r["author_token"])

    lines = [
        "# 知乎收藏夹 · 分组索引报告",
        "",
        f"- 文档总数：**{len(rows)}**（缺 frontmatter：{len(missing)}）",
        f"- 独立问题数：**{len(by_q)}**（其中 {len(multi_q)} 个问题收藏了多个回答）",
        f"- 独立作者数：**{len(by_a)}**（已过滤匿名/知乎用户；其中 {len(multi_a)} 位作者被收藏多次）",
        f"- 回答 `question_id` 覆盖：**{ans_with_qid} / {len(answer_rows)}**；全库 `author_token` 覆盖：**{has_at} / {len(rows)}**",
        "",
        "## 类型分布",
        "",
        "| 类型 | 数量 |",
        "|---|---:|",
    ]
    for k, v in type_cnt.most_common():
        lines.append(f"| {k or '(未知)'} | {v} |")

    lines.extend(["", "## 收藏年份分布", "", "| 年份 | 数量 |", "|---|---:|"])
    for k in sorted(year_cnt, reverse=True):
        lines.append(f"| {k or '(未知)'} | {year_cnt[k]} |")

    lines.extend(["", "## 一题多答 TOP 30", "", "| 回答数 | 问题 | question_id |", "|---:|---|---|"])
    for _, v in sorted(multi_q.items(), key=lambda x: -len(x[1]))[:30]:
        q = v[0]["question"].replace("|", "｜")[:60]
        qid = v[0]["question_id"] or "-"
        lines.append(f"| {len(v)} | {q} | {qid} |")

    lines.extend(["", "## 高频作者 TOP 30", "", "| 篇数 | 作者 | author_token |", "|---:|---|---|"])
    for _, v in sorted(multi_a.items(), key=lambda x: -len(x[1]))[:30]:
        a = v[0]["author"].replace("|", "｜")[:30]
        at = v[0]["author_token"] or "-"
        lines.append(f"| {len(v)} | {a} | {at} |")

    atomic_write_text(cfg.groups_md, "\n".join(lines) + "\n")

    return {
        "total": len(rows),
        "missing_frontmatter": len(missing),
        "xlsx_ok": xlsx_ok,
        "xlsx_note": xlsx_note,
    }
