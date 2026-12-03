"""zhihu-sync 统一命令行入口。

子命令：
  init       生成脱敏配置文件与运行目录
  login      启动浏览器并保存知乎登录态
  check      验证 Access Secret 环境变量并列出收藏夹
  bootstrap  从已有交付目录回填 known 索引（接管存量工作区）
  sync       单次枚举 + 持久化待办队列 + 分级抓取正文 + 主记录 + 索引重建
  upgrade    补齐 full_text=false 的摘要版文件（支持跳过标记与延迟复查）
  index      仅重建本地索引（CSV / JSON / 分组报告 / 可选 XLSX）
  status     输出当前队列、known 数量、浏览器探测等运行态概览
"""
import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .config import DEFAULT_HOME_DIR, SyncConfig, load_config, write_default_config
from .content import BrowserSession, ContentFetcher
from .indexer import build_index
from .lock import LockError, instance_lock
from .markdown import (
    TYPE_CN,
    build_stem,
    h2t,
    norm_key,
    parse_url,
    read_frontmatter_from_file,
    ts_to_date,
    write_markdown_archive,
)
from .openapi import OpenAPIError, ZhihuOpenClient, load_secret
from .record import append_records
from .state import (
    bootstrap_known_from_dirs,
    enqueue_discovered_items,
    load_state,
    mark_item_done,
    mark_item_failed,
    requeue_failed_items,
    save_state,
    update_favlist_checkpoint,
)


CommandResult = Tuple[int, Dict[str, Any]]


def _emit(payload: Dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2), flush=True)
    else:
        for k, v in payload.items():
            print(f"{k}: {v}", flush=True)


def _redact_secret(value: Any, secret: str) -> Any:
    if isinstance(value, str):
        return value.replace(secret, "[REDACTED]")
    if isinstance(value, dict):
        return {
            _redact_secret(key, secret): _redact_secret(item, secret)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact_secret(item, secret) for item in value]
    return value


def _append_run_log(
    cfg: SyncConfig, command: str, rc: int, payload: Dict[str, Any], secret: Optional[str]
) -> None:
    if cfg.log_dir is None:
        return
    try:
        now = datetime.now().astimezone()
        if rc == 3 and command in ("check", "sync"):
            # 接口错误详情可能回显已截断的凭据，日志只保留固定错误说明。
            payload = {**payload, "error": "知乎开放平台请求失败"}
        entry = {
            "ts": now.isoformat(timespec="seconds"),
            "command": command,
            "exit_code": rc,
            "result": _redact_secret(payload, secret) if secret else payload,
        }
        line = json.dumps(entry, ensure_ascii=False, allow_nan=False) + "\n"
        cfg.ensure_log_dir()
        with (cfg.log_dir / f"sync_{now:%Y%m%d}.log").open("ab", buffering=0) as log:
            log.write(line.encode("utf-8"))
    except (OSError, TypeError, ValueError, RecursionError):
        # 追加日志失败时，保留主命令的退出码。
        pass


def _cmd_init(args) -> int:
    target = Path(args.config).expanduser() if args.config else (DEFAULT_HOME_DIR / "config.json")
    write_default_config(target, output_dir=args.output_dir, state_dir=args.state_dir, log_dir=args.log_dir)
    cfg = load_config(config_path=str(target))
    cfg.ensure_dirs()
    _emit(
        {
            "ok": True,
            "config_file": str(target),
            "output_dir": str(cfg.output_dir),
            "state_dir": str(cfg.state_dir),
            "log_dir": str(cfg.log_dir) if cfg.log_dir else "",
            "browser_detected": cfg.browser_path or "",
        },
        args.json,
    )
    return 0


def _cmd_login(cfg: SyncConfig, args) -> CommandResult:
    with instance_lock(cfg.lock_file):
        browser = BrowserSession(cfg.browser_path, cfg.browser_profile_dir, port=cfg.browser_port)
        result = browser.wait_for_login(timeout_seconds=args.timeout)
    return (0 if result["ok"] else 1), result


def _cmd_check(cfg: SyncConfig, secret: Optional[str]) -> CommandResult:
    if not secret:
        return 2, {"ok": False, "error": f"环境变量 {cfg.secret_env_var} 未设置"}
    client = ZhihuOpenClient(secret, transport=cfg.transport)
    try:
        favlists = client.list_favlists()
    except OpenAPIError as exc:
        return 3, {"ok": False, "error": str(exc)}

    simple_fls = [
        {
            "url_token": str(fl.get("UrlToken") or ""),
            "title": (fl.get("Title") or "未命名收藏夹").strip(),
            "is_public": bool(fl.get("IsPublic")),
        }
        for fl in favlists
        if fl.get("UrlToken")
    ]
    return 0, {"ok": True, "favlist_count": len(simple_fls), "favlists": simple_fls}


def _cmd_status(cfg: SyncConfig, args) -> int:
    state = load_state(cfg.state_file)
    failed = state.get("failed") or []
    _emit(
        {
            "ok": True,
            "output_dir": str(cfg.output_dir),
            "log_dir": str(cfg.log_dir) if cfg.log_dir else "",
            "state_file": str(cfg.state_file),
            "browser_path": cfg.browser_path or "",
            "secret_configured": bool(load_secret(cfg.secret_env_var)),
            "known_count": len(state.get("known") or {}),
            "pending_count": len(state.get("pending") or []),
            "failed_count": len(failed),
            "failed_items": [
                {
                    "key": str(item.get("key") or ""),
                    "attempts": int(item.get("attempts") or 0),
                    "last_error": str(item.get("last_error") or ""),
                }
                for item in failed[:20]
            ],
            "favlists_tracked": len(state.get("favlists") or {}),
            "last_run": state.get("last_run") or {},
        },
        args.json,
    )
    return 0


def _cmd_bootstrap(cfg: SyncConfig) -> CommandResult:
    cfg.ensure_dirs()
    with instance_lock(cfg.lock_file):
        state = load_state(cfg.state_file)
        added = bootstrap_known_from_dirs(state, [cfg.articles_dir, cfg.videos_dir], cfg.output_dir)
        save_state(cfg.state_file, state)
    return 0, {"ok": True, "bootstrapped": added, "total_known": len(state["known"])}


def _cmd_index(cfg: SyncConfig) -> CommandResult:
    cfg.ensure_dirs()
    with instance_lock(cfg.lock_file):
        res = build_index(cfg)
    return 0, {"ok": True, **res}


def _cmd_sync(cfg: SyncConfig, args, secret: Optional[str]) -> CommandResult:
    cfg.ensure_dirs()
    max_consume = args.max if args.max is not None else cfg.max_items_per_run
    retry_applied = bool(args.retry_failed and not args.dry_run)

    with instance_lock(cfg.lock_file):
        state = load_state(cfg.state_file)
        retried_failed = 0
        if args.retry_failed:
            retried_failed = requeue_failed_items(state, apply=not args.dry_run)
            if retry_applied:
                save_state(cfg.state_file, state)
        discovered: List[Dict[str, Any]] = []
        failed_favlists = 0
        enumerated_favlists = 0

        if not args.queue_only:
            if not secret:
                return 2, {
                    "ok": False, "stage": "discover", "error": f"环境变量 {cfg.secret_env_var} 未设置",
                    "retried_failed": retried_failed, "retry_applied": retry_applied,
                }
            client = ZhihuOpenClient(secret, transport=cfg.transport)
            try:
                all_fls = client.list_favlists()
            except OpenAPIError as exc:
                return 3, {
                    "ok": False, "stage": "discover", "error": str(exc),
                    "retried_failed": retried_failed, "retry_applied": retry_applied,
                }

            target_tokens = set(args.favlist or cfg.favlist_tokens or [])
            targets = [
                (str(fl.get("UrlToken")), (fl.get("Title") or "未命名收藏夹").strip())
                for fl in all_fls
                if fl.get("UrlToken") and (not target_tokens or str(fl.get("UrlToken")) in target_tokens)
            ]

            for tok, fl_title in targets:
                enumerated_favlists += 1
                try:
                    items, complete = client.fetch_favlist_contents(tok, gap=cfg.enum_gap_seconds)
                except OpenAPIError:
                    failed_favlists += 1
                    continue

                prev_cp = int((state.get("favlists", {}).get(tok) or {}).get("checkpoint_ts") or 0)
                cutoff = max(0, prev_cp - cfg.overlap_window_seconds) if prev_cp > 0 else 0
                max_fav_ts = prev_cp

                for it in items:
                    url = str(it.get("Url") or "").strip()
                    fav_ts = int(it.get("FavTime") or 0)
                    if not url or fav_ts <= 0:
                        continue
                    if fav_ts > max_fav_ts:
                        max_fav_ts = fav_ts
                    if cutoff > 0 and fav_ts < cutoff:
                        continue
                    typ = str(it.get("ContentType") or parse_url(url)[0] or "unknown").lower()
                    author = ((it.get("Author") or {}).get("Name") or "").strip() or "匿名用户"
                    discovered.append(
                        {
                            "key": norm_key(url),
                            "url": url,
                            "title": h2t(it.get("Title") or "") or "无标题",
                            "author": author,
                            "type": typ,
                            "fav_ts": fav_ts,
                            "collection": fl_title,
                            "collection_token": tok,
                            "summary": h2t(it.get("Summary") or ""),
                        }
                    )

                update_favlist_checkpoint(state, tok, fl_title, max_fav_ts, complete=complete)

        # 原子持久化待办队列 + 追加主记录
        enqueue_stats = {"enqueued": 0, "updated_collections": 0}
        record_stats = {"added_to_record": 0}
        if not (args.dry_run and args.queue_only):
            enqueue_stats = enqueue_discovered_items(state, discovered)
            if discovered:
                record_stats = append_records(cfg.record_file, discovered)
            save_state(cfg.state_file, state)

        if args.dry_run:
            return (0 if failed_favlists == 0 else 4), {
                "ok": failed_favlists == 0,
                "dry_run": True,
                "enumerated_favlists": enumerated_favlists,
                "failed_favlists": failed_favlists,
                "discovered": len(discovered),
                **enqueue_stats,
                "pending_total": len(state.get("pending") or []),
                "retried_failed": retried_failed,
                "retry_applied": retry_applied,
                "dead_lettered": 0,
                "failed_count": len(state.get("failed") or []),
                **record_stats,
            }

        # 消费阶段：即使本次零新增，只要 pending 非空仍继续消化
        pending = list(state.get("pending") or [])
        to_process = pending[:max_consume] if max_consume and max_consume > 0 else pending

        browser = BrowserSession(cfg.browser_path, cfg.browser_profile_dir, port=cfg.browser_port)
        fetcher = ContentFetcher(
            browser=browser,
            article_prefer_browser=cfg.article_prefer_browser,
            direct_fail_threshold=cfg.direct_fail_threshold,
            no_browser=args.no_browser,
        )

        written_cnt = 0
        direct_cnt = 0
        cdp_cnt = 0
        summary_cnt = 0
        write_errors = 0
        dead_lettered = 0

        try:
            for item in to_process:
                url = item["url"]
                typ, cid = parse_url(url)
                typ = typ or item.get("type") or "unknown"

                # P0 修复：每轮显式重置 got = None，杜绝上一条元数据串值
                got: Optional[Dict[str, Any]] = None
                if not args.summary_only and cid:
                    got = fetcher.fetch(typ, cid)

                title = item.get("title") or "无标题"
                author = item.get("author") or "匿名用户"
                fav_date = ts_to_date(item.get("fav_ts"))
                collections = item.get("collections") or ([item["collection"]] if item.get("collection") else [])

                if got:
                    src = got.pop("_source", "direct")
                    if src == "direct":
                        direct_cnt += 1
                    else:
                        cdp_cnt += 1
                    title = got.get("title") or title
                    author = got.get("author") or author
                    body = got["body"]
                    full_text = True
                else:
                    summary = item.get("summary") or ""
                    body = (summary + "\n\n（以上为开放平台摘要，未取到完整正文）") if summary else "（无正文内容）"
                    full_text = False
                    summary_cnt += 1

                g = got or {}
                qid = str(g.get("question_id") or "")
                meta = {
                    "title": title,
                    "type": TYPE_CN.get(typ, typ),
                    "type_en": typ,
                    "author": author,
                    "author_token": str(g.get("author_token") or ""),
                    "question": str(g.get("question_title") or title),
                    "question_id": qid,
                    "question_url": f"https://www.zhihu.com/question/{qid}" if qid else "",
                    "fav_date": fav_date,
                    "url": url,
                    "content_id": str(cid or ""),
                    "collection": collections[0] if collections else "",
                    "collections": collections,
                    "full_text": full_text,
                    "voteup": g.get("voteup") or "",
                }

                target_dir = cfg.videos_dir if meta["type"] == "视频" else cfg.articles_dir
                stem = build_stem(title, typ, author, fav_date)
                try:
                    out_path, _ = write_markdown_archive(
                        target_dir=target_dir,
                        stem=stem,
                        meta=meta,
                        body=body,
                        summary_only=not full_text,
                    )
                    rel_file = out_path.relative_to(cfg.output_dir).as_posix()
                except Exception as exc:
                    write_errors += 1
                    if mark_item_failed(state, key=item["key"], error=str(exc), max_attempts=3):
                        dead_lettered += 1
                    save_state(cfg.state_file, state)
                else:
                    mark_item_done(
                        state,
                        key=item["key"],
                        url=url,
                        rel_file=rel_file,
                        fav_ts=int(item.get("fav_ts") or 0),
                        collections=collections,
                    )
                    save_state(cfg.state_file, state)
                    written_cnt += 1

                if cfg.fetch_gap_seconds > 0:
                    time.sleep(cfg.fetch_gap_seconds)
        finally:
            browser.close()

        index_stats = build_index(cfg) if (written_cnt > 0 or not cfg.index_json.exists()) else {"skipped": True}
        failed_count = len(state.get("failed") or [])
        state["last_run"] = {
            "at": int(time.time()),
            "written": written_cnt,
            "pending_left": len(state.get("pending") or []),
            "failed_favlists": failed_favlists,
            "write_errors": write_errors,
            "retried_failed": retried_failed,
            "dead_lettered": dead_lettered,
            "failed_count": failed_count,
        }
        save_state(cfg.state_file, state)

        ok = (failed_favlists == 0) and (write_errors == 0)
        return (0 if ok else 4), {
            "ok": ok,
            "enumerated_favlists": enumerated_favlists,
            "failed_favlists": failed_favlists,
            **enqueue_stats,
            **record_stats,
            "processed": written_cnt,
            "direct": direct_cnt,
            "cdp": cdp_cnt,
            "summary_only": summary_cnt,
            "write_errors": write_errors,
            "retried_failed": retried_failed,
            "retry_applied": retry_applied,
            "dead_lettered": dead_lettered,
            "failed_count": failed_count,
            "pending_left": len(state.get("pending") or []),
            "index": index_stats,
        }


def _cmd_upgrade(cfg: SyncConfig, args) -> CommandResult:
    cfg.ensure_dirs()
    with instance_lock(cfg.lock_file):
        targets = []
        for d in (cfg.articles_dir, cfg.videos_dir):
            if not d.is_dir():
                continue
            for p in sorted(d.rglob("*.md")):
                fm = read_frontmatter_from_file(p)
                if not fm:
                    continue
                if fm.get("full_text") is not False:
                    continue
                if fm.get("upgrade_skip") is True and not args.force:
                    continue
                if args.only_type and fm.get("type_en") != args.only_type:
                    continue
                targets.append((p, fm))

        if args.max and args.max > 0:
            targets = targets[: args.max]

        browser = BrowserSession(cfg.browser_path, cfg.browser_profile_dir, port=cfg.browser_port)
        fetcher = ContentFetcher(
            browser=browser,
            article_prefer_browser=cfg.article_prefer_browser,
            direct_fail_threshold=cfg.direct_fail_threshold,
            no_browser=args.no_browser,
        )

        upgraded = 0
        skipped = 0
        try:
            for p, fm in targets:
                url = str(fm.get("url") or "")
                typ, cid = parse_url(url)
                typ = typ or str(fm.get("type_en") or "article")
                got = fetcher.fetch(typ, cid) if cid else None
                if not got:
                    skipped += 1
                    continue
                meta = dict(fm)
                qid = str(got.get("question_id") or fm.get("question_id") or "")
                meta.update(
                    {
                        "title": got.get("title") or fm.get("title") or "",
                        "author": got.get("author") or fm.get("author") or "匿名用户",
                        "author_token": str(got.get("author_token") or fm.get("author_token") or ""),
                        "question": str(got.get("question_title") or fm.get("question") or ""),
                        "question_id": qid,
                        "question_url": f"https://www.zhihu.com/question/{qid}" if qid else fm.get("question_url", ""),
                        "full_text": True,
                    }
                )
                meta.pop("upgrade_skip", None)
                meta.pop("skip_reason", None)
                write_markdown_archive(
                    target_dir=p.parent,
                    stem=p.stem,
                    meta=meta,
                    body=got["body"],
                    summary_only=False,
                    path_override=p,
                )
                upgraded += 1
                if cfg.fetch_gap_seconds > 0:
                    time.sleep(cfg.fetch_gap_seconds)
        finally:
            browser.close()

        if upgraded > 0:
            build_index(cfg)

        return 0, {"ok": True, "candidates": len(targets), "upgraded": upgraded, "skipped": skipped}


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", default=argparse.SUPPRESS, help="配置文件路径（默认 ~/.zhihu-sync/config.json）")
    common.add_argument("--output-dir", default=argparse.SUPPRESS, help="交付物输出目录覆盖")
    common.add_argument("--state-dir", default=argparse.SUPPRESS, help="运行态目录覆盖")
    common.add_argument("--log-dir", default=argparse.SUPPRESS, help="运行日志目录覆盖（空字符串关闭日志）")
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="以 JSON 格式输出结果")

    p = argparse.ArgumentParser(prog="zhihu-sync", parents=[common], description="跨平台知乎收藏采集与本地知识归档 CLI")

    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("init", parents=[common], help="初始化配置文件与目录")
    p_login = sub.add_parser("login", parents=[common], help="打开浏览器登录知乎并保存登录态")
    p_login.add_argument("--timeout", type=int, default=180, help="等待登录的秒数（默认 180）")
    sub.add_parser("check", parents=[common], help="验证 Access Secret 与收藏夹接口")
    sub.add_parser("status", parents=[common], help="查看当前同步队列与环境状态")
    sub.add_parser("bootstrap", parents=[common], help="扫描现有交付目录回填 known 索引")
    sub.add_parser("index", parents=[common], help="重建 CSV/JSON/分组报告/可选 XLSX 索引")

    p_sync = sub.add_parser("sync", parents=[common], help="执行增量发现与正文归档")
    p_sync.add_argument("--favlist", action="append", help="仅同步指定 UrlToken 的收藏夹，可多次传入")
    p_sync.add_argument("--max", type=int, default=None, help="单次最多消费多少条待办正文")
    p_sync.add_argument("--dry-run", action="store_true", help="只枚举入队与更新主记录，不抓取正文")
    p_sync.add_argument("--queue-only", action="store_true", help="跳过开放平台枚举，仅消化现有 pending 队列")
    p_sync.add_argument(
        "--retry-failed", action="store_true",
        help="重置并重试 failed 死信队列（配合 --dry-run 时仅预演重试，不为重试写入状态文件）",
    )
    p_sync.add_argument("--no-browser", action="store_true", help="禁用浏览器回落，直连失败时落为摘要版")
    p_sync.add_argument("--summary-only", action="store_true", help="仅生成摘要版，不请求内部正文接口")

    p_upg = sub.add_parser("upgrade", parents=[common], help="补齐 full_text=false 的摘要版文件")
    p_upg.add_argument("--max", type=int, default=0, help="最多处理条数（0=不限）")
    p_upg.add_argument("--only-type", default="", help="仅补齐指定类型（如 article / answer）")
    p_upg.add_argument("--no-browser", action="store_true", help="禁用浏览器回落")
    p_upg.add_argument("--force", action="store_true", help="忽略 upgrade_skip 标记强制重试")

    return p


def main(argv: Optional[List[str]] = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, NotImplementedError, OSError, TypeError, ValueError):
            pass

    parser = build_parser()
    args = parser.parse_args(argv)
    args.config = getattr(args, "config", None)
    args.output_dir = getattr(args, "output_dir", None)
    args.state_dir = getattr(args, "state_dir", None)
    args.log_dir = getattr(args, "log_dir", None)
    args.json = bool(getattr(args, "json", False))
    cfg = None
    secret = None
    command_raised = False
    try:
        if args.command == "init":
            return _cmd_init(args)

        cfg = load_config(
            config_path=args.config,
            output_dir_override=args.output_dir,
            state_dir_override=args.state_dir,
            log_dir_override=args.log_dir,
        )
        if args.command == "status":
            return _cmd_status(cfg, args)

        if cfg.log_dir is not None or args.command in ("check", "sync"):
            secret = load_secret(cfg.secret_env_var)
        if args.command == "login":
            rc, payload = _cmd_login(cfg, args)
        elif args.command == "check":
            rc, payload = _cmd_check(cfg, secret)
        elif args.command == "bootstrap":
            rc, payload = _cmd_bootstrap(cfg)
        elif args.command == "index":
            rc, payload = _cmd_index(cfg)
        elif args.command == "sync":
            rc, payload = _cmd_sync(cfg, args, secret)
        else:
            rc, payload = _cmd_upgrade(cfg, args)
    except Exception as exc:
        command_raised = True
        rc = 5 if isinstance(exc, LockError) else 1
        payload = {"ok": False, "error": str(exc)}
        if secret is None:
            try:
                secret = load_secret(cfg.secret_env_var) if cfg is not None else load_secret()
            except Exception:
                pass
    if cfg is not None and args.command not in ("init", "status"):
        _append_run_log(cfg, args.command, rc, payload, secret)
    if command_raised and secret:
        payload = _redact_secret(payload, secret)
    _emit(payload, args.json)
    return rc


if __name__ == "__main__":
    sys.exit(main())
