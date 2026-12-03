---
name: zhihu-sync
description: 通过跨平台 CLI `zhihu-sync` 将知乎账号收藏夹增量导出为带 YAML frontmatter 的本地 Markdown、主记录与索引表格。适用于知乎收藏备份、本地知识库归档及跨设备迁移。
---

# 知乎收藏本地归档

用 `zhihu-sync` CLI 归档知乎收藏。各平台的安装、首次配置与定时任务步骤见 [README.md](../../README.md)。

## 四分离原则

- 代码仓库存放在独立项目目录。
- Markdown、收藏记录和链接表格写入 `--output-dir` 指定的交付目录。
- 运行日志写入 `--log-dir` 指定的目录，用 `status --json` 核对生效路径。
- 配置、状态、锁和浏览器登录态默认保存在本机的 `~/.zhihu-sync/`。

## 调度命令

| 任务 | 命令 |
| --- | --- |
| 确认配置与队列 | `zhihu-sync status --json` |
| 保存浏览器登录态 | `zhihu-sync login --timeout 180 --json`，由用户在浏览器内完成登录 |
| 检查开放平台访问 | `zhihu-sync check --json` |
| 接管已有归档 | `zhihu-sync --output-dir "<已有归档目录>" bootstrap --json` |
| 增量归档 | `zhihu-sync sync --max 30 --json` |
| 补齐摘要版全文 | `zhihu-sync upgrade --max 20 --json`，可用 `--only-type article` 限定类型 |
| 重建索引 | `zhihu-sync index --json` |

`sync --dry-run` 仅枚举、入队和更新收藏记录。`sync --queue-only` 仅消费已入队条目。`--favlist <UrlToken>` 可重复指定收藏夹。无浏览器时可对 `sync` 或 `upgrade` 加 `--no-browser`。同步时，未取到全文的条目会保存为摘要。

## 密钥与结果

- 用 `status` 的 `secret_configured` 确认访问密钥是否已配置。只从环境读取密钥，禁止在命令参数、配置、日志或回复中写入密钥。
- 结合退出码、`ok`、`failed_favlists` 和 `write_errors` 判断本轮是否异常。若 `pending_left` 大于 0，可用 `sync --queue-only --json` 继续处理。
- `failed_count` 是当前死信队列总数，`dead_lettered` 是本轮移入数量。条目连续 3 次写盘失败后移入 `failed`，后续枚举会跳过。
- `zhihu-sync sync --retry-failed` 重置并重试 `failed` 死信队列。配合 `--dry-run` 时仅预演重试，不为重试写入状态文件。再加 `--queue-only` 可跳过枚举，使状态文件保持不变。`zhihu-sync status --json` 的 `failed_items` 返回前 20 条死信的内容键、尝试次数和最近一次错误。
- `direct`、`cdp` 和 `summary_only` 分别表示本轮直连抓取、浏览器抓取和摘要回落的条目数。
