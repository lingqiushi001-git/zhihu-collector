# zhihu-sync

跨平台知乎收藏归档工具，支持 Windows、macOS 和 Linux。将收藏增量导出为本地 Markdown、收藏记录和索引表格。未处理完的条目保留在待办队列中，下次同步继续处理。

本工具仅负责知乎采集与本地工作区归档。

## 独立仓库与四分离

本仓库是独立项目，建议放在 OneDrive 之外（如 `~/Projects/zhihu-collector`）。虚拟环境、`__pycache__`、锁文件和 Git 版本管理元数据均不适合同步到云盘。

| 内容 | 推荐位置 |
| --- | --- |
| 代码仓库 | 本目录，包含 `pyproject.toml`、`plugin.json`、`src/zhihu_sync_cli/` 和 `skills/zhihu-sync/SKILL.md` |
| 交付物 | 自选同步盘或任意目录，通过 `--output-dir` 指定 |
| 运行日志 | 自选同步盘或任意目录，通过 `--log-dir` 指定 |
| 本机运行态 | `~/.zhihu-sync/`，保存配置、运行状态和浏览器登录态 |

首次使用时运行 `zhihu-sync init --output-dir <交付物目录> --log-dir <日志目录>`。将占位符替换为所选目录的绝对路径。默认配置文件、运行状态和浏览器配置分别位于 `~/.zhihu-sync/config.json`、`~/.zhihu-sync/state/` 和 `~/.zhihu-sync/browser_profile/`。已有配置可直接编辑 `output_dir` 和 `log_dir`，以保留其他设置。

配置 `log_dir` 后，`login`、`check`、`bootstrap`、`index`、`sync` 和 `upgrade` 会在结束时向当天的 `sync_YYYYMMDD.log` 追加一条 JSONL（逐行 JSON）记录。记录包含本地时间、命令名、退出码和结果，访问密钥会脱敏。日志写入失败时保留命令退出码。`--log-dir` 优先于配置文件，未设置或显式传入空字符串时关闭文件日志。相对路径以配置文件所在目录为基准，没有配置路径时以当前目录为基准。可用 `zhihu-sync status --json` 核对生效目录。

## Windows 四步开箱即用

1. 安装 Python 3.9 或更高版本，以及 Microsoft Edge 或 Google Chrome。在 PowerShell 中运行 `py --version` 确认 Python 可用。
2. 在仓库根目录（含 `pyproject.toml`）创建并激活虚拟环境，先升级 `pip`，再执行普通安装。
   ~~~powershell
   py -m venv .venv
   .\.venv\Scripts\Activate.ps1
   py -m pip install --upgrade pip
   py -m pip install .
   ~~~
3. 在知乎开放平台申请访问密钥（Access Secret）。打开 Windows 的「编辑帐户的环境变量」，新增用户变量 `ZHIHU_ACCESS_SECRET` 并填入密钥。CLI 优先读取进程环境变量，缺失或为空时从当前 Windows 用户级环境变量只读回落。[知乎开放平台](https://developer.zhihu.com/profile)
4. 将示例中的目录占位符替换为所选目录的绝对路径，再初始化、登录、检查并同步。请在打开的浏览器窗口内完成知乎登录，工具检测到登录成功后会关闭窗口并保存登录态。
   ~~~powershell
   $sync = (Resolve-Path '.\.venv\Scripts\zhihu-sync.exe').Path
   & $sync init --output-dir '<交付物目录>' --log-dir '<日志目录>' --json
   & $sync login --timeout 180 --json
   & $sync check --json
   & $sync sync --max 30 --json
   ~~~

### Windows 计划任务（PowerShell）

完成初始化和首次登录后，计划任务只需直接调用 `zhihu-sync.exe sync --max 30 --json`。配置任务时填写可执行文件的绝对路径和参数。任务以同一 Windows 用户运行，可复用用户级环境变量、浏览器登录态和已配置的 `log_dir`。以下注册示例每天 09:00 在该用户登录期间运行，无需额外的 `.ps1` 包装脚本。[Microsoft 计划任务文档](https://learn.microsoft.com/en-us/powershell/module/scheduledtasks/register-scheduledtask)

~~~powershell
$sync = (Resolve-Path '.\.venv\Scripts\zhihu-sync.exe').Path
$action = New-ScheduledTaskAction -Execute $sync -Argument 'sync --max 30 --json' -WorkingDirectory $PWD.Path
$trigger = New-ScheduledTaskTrigger -Daily -At '09:00'
$account = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $account -LogonType Interactive
Register-ScheduledTask -TaskName 'zhihu-sync' -Action $action -Trigger $trigger -Principal $principal
Start-ScheduledTask -TaskName 'zhihu-sync'
~~~

## macOS/Linux 使用流程

安装 Python 3.9 或更高版本及 Chrome 或 Edge，在仓库根目录（含 `pyproject.toml`）创建并激活虚拟环境，先升级 `pip`，再执行普通安装。将示例占位符替换为自己的访问密钥和所选目录的绝对路径。

~~~bash
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install --upgrade pip
python3 -m pip install .
export ZHIHU_ACCESS_SECRET='<访问密钥>'
zhihu-sync init --output-dir '<交付物目录>' --log-dir '<日志目录>' --json
zhihu-sync login --timeout 180 --json
zhihu-sync check --json
zhihu-sync sync --max 30 --json
~~~

## 开发者本地调试

激活虚拟环境并升级 `pip` 后，在仓库根目录执行 `pip install -e .` 进行可编辑安装。旧版 `pip`（如 21.2）不支持 PEP 660 可编辑安装，可能报缺少 `setup.py`。

## 登录与归档

- `zhihu-sync login` 打开独立的 Chrome 或 Edge 浏览器配置。默认等待 180 秒，可用 `--timeout` 调整。成功退出码为 0，失败或超时返回非零退出码。
- `ZHIHU_ACCESS_SECRET` 用于开放平台收藏夹接口。浏览器登录态用于正文抓取。默认配置保存在 `~/.zhihu-sync/config.json`，运行状态和浏览器登录态保存在同一用户目录下。
- `~/.zhihu-sync/browser_profile` 包含本地浏览器登录态，请勿同步到公共云盘或与他人共享。
- `zhihu-sync status --json` 查看环境和待办队列，`zhihu-sync sync --queue-only --json` 继续处理队列，`zhihu-sync upgrade --max 20 --json` 补齐已归档的摘要版全文。
- `zhihu-sync index --json` 重建索引。如果 Excel 持续占用目标工作簿，CSV 和 JSON 索引仍可生成。关闭工作簿后可重跑索引命令。

`status` 和 `sync` 的 JSON 输出中，`failed_count` 表示当前死信队列的条目总数。同一条目连续 3 次写盘失败后会从待办队列移入状态文件的 `failed` 死信队列，后续枚举会跳过该条目。`sync` 的 `dead_lettered` 表示本轮移入死信队列的数量。

`zhihu-sync sync --retry-failed` 重置并重试 `failed` 死信队列。配合 `--dry-run` 时仅预演重试，不为重试写入状态文件。再加 `--queue-only` 可跳过枚举，使状态文件保持不变。`zhihu-sync status --json` 的 `failed_items` 返回前 20 条死信的内容键、尝试次数和最近一次错误。
