"""持久化同步状态与待办队列。

核心设计（修复原链路的 P0 发现/落盘耦合问题）：
1. 每个收藏夹按稳定 `UrlToken` 维护独立 `checkpoint_ts`（UTC Unix 秒），不再使用全局单点时间。
2. 允许 `overlap_window_seconds`（如 60 秒）重叠窗口 + 按内容键 `type:id` 去重，避免同秒或边界漏抓。
3. 发现阶段一次性把新增条目写入持久化 `pending` 队列并原子提交，再推进完整扫描收藏夹的定位；
   消费阶段按 `--max` 从 `pending` 队列取出处理，即使截断或失败，未完成条目仍在队列中，次日零新增也会继续消化。
4. 独立记录 `known_items`（`key -> {collections, first_fav_ts, file_path}`），支持多收藏夹归属追踪与精确去重。
"""
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from .lock import atomic_write_json
from .markdown import norm_key, read_frontmatter_from_file


DEFAULT_STATE = {
    "version": 1,
    "favlists": {},      # token -> {"title": str, "checkpoint_ts": int, "last_complete_at": int}
    "pending": [],       # list of pending task dicts
    "known": {},         # content_key -> {"url": str, "collections": [str], "file": str, "fav_ts": int}
    "last_run": {},
}


def load_state(state_path: Path) -> Dict[str, Any]:
    import json

    if state_path.exists():
        with open(state_path, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict):
                for k, v in DEFAULT_STATE.items():
                    data.setdefault(k, v if not isinstance(v, (dict, list)) else type(v)(v))
                return data
    return {
        "version": 1,
        "favlists": {},
        "pending": [],
        "known": {},
        "last_run": {},
    }


def save_state(state_path: Path, state: Dict[str, Any]) -> None:
    atomic_write_json(state_path, state, indent=2)


def bootstrap_known_from_dirs(state: Dict[str, Any], scan_dirs: List[Path], output_root: Path) -> int:
    """从现有交付目录回填 known 索引（用于首次接管存量工作区）。"""
    known = state.setdefault("known", {})
    added = 0
    for d in scan_dirs:
        if not d.is_dir():
            continue
        for md_path in sorted(d.rglob("*.md")):
            fm = read_frontmatter_from_file(md_path)
            if not fm:
                continue
            url = str(fm.get("url") or "").strip()
            if not url:
                continue
            key = norm_key(url)
            rel_file = md_path.relative_to(output_root).as_posix()
            colls = fm.get("collections")
            if not isinstance(colls, list):
                c = str(fm.get("collection") or "").strip()
                colls = [c] if c else []
            if key not in known:
                known[key] = {
                    "url": url,
                    "collections": colls,
                    "file": rel_file,
                    "fav_ts": 0,
                }
                added += 1
            else:
                if not known[key].get("file"):
                    known[key]["file"] = rel_file
    return added


def enqueue_discovered_items(
    state: Dict[str, Any],
    discovered: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """将枚举发现的条目去重后加入 pending 队列，并更新多收藏夹归属。

    discovered 元素格式：
      {"key": str, "url": str, "title": str, "author": str, "type": str,
       "fav_ts": int, "collection": str, "collection_token": str, "summary": str}
    """
    known = state.setdefault("known", {})
    pending = state.setdefault("pending", [])
    pending_keys = {p["key"] for p in pending if p.get("key")}

    new_enqueued = 0
    updated_collections = 0

    for item in discovered:
        key = item["key"]
        coll = item.get("collection") or ""
        if key in known:
            # 已归档或已知内容：若来自新收藏夹，补充其多收藏夹归属
            colls = known[key].setdefault("collections", [])
            if coll and coll not in colls:
                colls.append(coll)
                updated_collections += 1
            continue

        if key in pending_keys:
            for p in pending:
                if p.get("key") == key and coll:
                    p_colls = p.setdefault("collections", [])
                    if coll not in p_colls:
                        p_colls.append(coll)
            continue

        entry = dict(item)
        entry["collections"] = [coll] if coll else []
        entry["enqueued_at"] = int(time.time())
        pending.append(entry)
        pending_keys.add(key)
        new_enqueued += 1

    # 按收藏时间升序排队消费（先旧后新，便于断点续跑）
    pending.sort(key=lambda x: int(x.get("fav_ts") or 0))
    return {"enqueued": new_enqueued, "updated_collections": updated_collections}


def mark_item_done(
    state: Dict[str, Any],
    key: str,
    url: str,
    rel_file: str,
    fav_ts: int,
    collections: List[str],
) -> None:
    """把已完成条目从 pending 移入 known。"""
    state["pending"] = [p for p in state.get("pending", []) if p.get("key") != key]
    known = state.setdefault("known", {})
    existing = known.get(key, {})
    merged_colls = list(existing.get("collections") or [])
    for c in collections:
        if c and c not in merged_colls:
            merged_colls.append(c)
    known[key] = {
        "url": url,
        "collections": merged_colls,
        "file": rel_file,
        "fav_ts": fav_ts,
    }


def update_favlist_checkpoint(
    state: Dict[str, Any],
    token: str,
    title: str,
    max_fav_ts: int,
    complete: bool,
) -> None:
    """仅当该收藏夹本次枚举完整成功时推进其 checkpoint_ts。"""
    fl_map = state.setdefault("favlists", {})
    rec = fl_map.setdefault(token, {"title": title, "checkpoint_ts": 0, "last_complete_at": 0})
    rec["title"] = title
    if complete:
        if max_fav_ts > int(rec.get("checkpoint_ts") or 0):
            rec["checkpoint_ts"] = max_fav_ts
        rec["last_complete_at"] = int(time.time())
