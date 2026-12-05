# CodexAutoPilot

在 macOS 和 Windows 上查看 Codex 订阅额度，把因额度耗尽而中断的会话加入队列。开启自动续跑后，工具等待额度恢复，核对账号和最新中断记录，再向原会话提交一轮继续请求。首次启动以及从 0.1.0 升级时，调度默认暂停。

![使用虚构会话展示的本地控制台](docs/console.png)

## 一键安装 · 0.2.0

| 设备 | 下载 | 解压后双击 |
| --- | --- | --- |
| macOS 13+ · Apple Silicon / Intel | [macOS 安装包](https://github.com/houzengxun/CodexAutoPilot/releases/latest/download/CodexAutoPilot-0.2.0-macOS.zip) | `install.command` |
| Windows 10/11 64 位 · x64 / ARM64 | [Windows 安装包](https://github.com/houzengxun/CodexAutoPilot/releases/latest/download/CodexAutoPilot-0.2.0-Windows.zip) | `Install.cmd` |

完整解压 ZIP 后双击安装入口。安装器自动选择架构，自带 Python，使用当前用户权限，启动后打开本地控制台。使用续跑功能前，请在本机安装并登录 Codex。macOS 使用原生窗口，Windows 使用默认浏览器，并添加开始菜单快捷方式和登录启动项。升级时再次运行新版安装器即可，配置和任务队列保存在用户数据目录。

下载包采用社区发行方式。macOS 桌面壳使用本地签名，Windows 入口为命令脚本，首次运行可能需要在系统提示中确认来源。发布页提供 SHA256SUMS.txt。运行时来自 [Astral python-build-standalone](https://github.com/astral-sh/python-build-standalone/releases/tag/20261201)，保留压缩包内的许可证。

Windows 数据目录为 `%LOCALAPPDATA%\CodexAutoPilot`。登录状态、额度和子会话协议随 Codex 版本变化。若使用自定义 CLI 位置，可将 CODEX_BIN 设置为本机 codex.exe 的完整路径后重新启动。

安装包目录中也提供命令行入口。macOS 用 `./cap status`，Windows PowerShell 用 `.\cap.cmd status`。把 `status` 换成 `uninstall` 可停止后台并移除登录启动项，保留本机任务数据。

## macOS 从源码安装

需要 macOS、Python 3.10 或更高版本，以及已登录的 Codex。Python 后端仅使用标准库。可选桌面壳需要 macOS 13+ 和 Xcode 命令行工具，构建脚本面向本机 CPU 架构。已在 Apple Silicon 上构建。

从本仓库下载源码或使用 GitHub 的 Code 菜单克隆，然后在源码目录运行：

```sh
./bin/cap setup
./bin/cap status
```

也可以双击 install.command。安装器会探测 CLI、读取额度、安装当前用户的 LaunchAgent，并在具备构建工具时生成桌面 App。请将源码放在长期保留的位置，LaunchAgent 会使用这个目录。运行 status 可查看实际控制台地址，默认端口为 8787，端口占用时自动顺延。

## 从观察到续跑

1. 在控制台查看额度，或运行 `./bin/cap detect` 列出中断记录。
2. 用 `./bin/cap add <thread_id>` 选择要接管的会话。自动导入默认关闭。
3. 运行 `./bin/cap once --dry-run` 预演一轮。符合派发条件的计划会追加到数据目录的 `dry_run_sent.jsonl`，正式队列的轮次和占位记录保持原值。
4. 用 `./bin/cap once` 手动执行一次调度，或在控制台点「启动」持续调度。点「停止」暂停后续调度，启停选择会保存在本机。已经送达 Codex 的一轮会继续执行。

```sh
./bin/cap tasks
./bin/cap priority <ID> 9
./bin/cap pause <ID>
./bin/cap resume <ID>
./bin/cap config show
./bin/cap doctor
./bin/cap logs -n 80
./bin/cap uninstall
```

uninstall 会卸载 LaunchAgent，保留本机队列和配置。默认并发数为 1，每个任务最多尝试 12 轮，每日上限为 40 次。

## 数据与兼容性

额度读取优先使用 Codex app-server，其次向 chatgpt.com 的额度接口提交当前 access token，离线时可以展示本地 rollout 或缓存。自动派发要求当前账号与任务绑定一致、在线额度已确认、最新一轮仍为额度中断。订阅读数与本地状态库的格式取决于所安装的 Codex 版本。

本工具读取 CODEX_HOME（默认 ~/.codex）中的登录状态、会话记录和 SQLite 文件。登录续期由 Codex 管理。队列、事件、演练记录及配置存放在当前用户的 ~/Library/Application Support/CodexAutoPilot。Web 控制台监听本机回环地址。分享日志或截图前请检查会话标题、路径和账号字段。

发送超时会进入核对阶段。观察到新一轮后按其状态更新；超过核对期限仍无法确认时，任务显示失败并保留不确定记录。请先打开原会话核实进度，再决定是否人工重试。多代理子会话可能需要从父会话继续。

## 本地验证和演示

```sh
python3 -m unittest discover -v
python3 tests/integration_live.py
python3 tools/mock-serve.py --port 8877
```

集成测试使用临时目录、假 Codex 子进程、SQLite 和本地随机端口。最后一条命令启动独立演示控制台，使用虚构的会话和额度。

本项目采用 [MIT 许可证](LICENSE)。
