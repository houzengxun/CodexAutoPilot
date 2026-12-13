<p align="center"><img src="docs/app-icon.png" width="78" height="78" alt=""></p>
<h1 align="center">CodexAutoPilot</h1>
<p align="center"><strong>Codex 额度用完了？等额度恢复，把原来的会话接着跑。</strong></p>
<p align="center">
  <a href="https://github.com/houzengxun/CodexAutoPilot/releases/download/v0.2.5/CodexAutoPilot-0.2.5-macOS.zip"><strong>下载 macOS 版</strong></a> ·
  <a href="https://github.com/houzengxun/CodexAutoPilot/releases/download/v0.2.5/CodexAutoPilot-0.2.5-Windows.zip"><strong>下载 Windows 版</strong></a> ·
  <a href="https://github.com/houzengxun/CodexAutoPilot/releases/latest">版本说明</a>
</p>

CodexAutoPilot 在本机监看 Codex 的 5 小时和每周额度。开启自动续跑后，它会记住因额度耗尽而中断的会话，等在线额度恢复，核对账号和中断记录，再向原会话发送继续请求。

![控制台演示。左侧显示两个额度窗口的余量和重置时间，右侧显示哪些会话在等待额度、已排入 Codex 或已完成。](docs/quota-dashboard.png)

*控制台实拍，使用虚构会话。图中每周额度仍有余量，但 5 小时额度已用尽，因此会话继续等待。*

## 安装与首次启动

| 你的设备 | 下载 v0.2.5 | 完整解压后双击 |
| --- | --- | --- |
| Apple 芯片 Mac（M 系列），macOS 13 或更新版本 | [macOS 安装包](https://github.com/houzengxun/CodexAutoPilot/releases/download/v0.2.5/CodexAutoPilot-0.2.5-macOS.zip) | `install.command` |
| Windows 10 / 11，x64 或 ARM64 | [Windows 安装包](https://github.com/houzengxun/CodexAutoPilot/releases/download/v0.2.5/CodexAutoPilot-0.2.5-Windows.zip) | `Install.cmd` |

1. 在这台电脑上安装并登录 Codex，打开一次你要继续的会话。使用 ChatGPT 账号登录 CLI 并选择 GPT‑6.3 Astra 时，请使用 [Codex CLI 0.177.1 或更新版本](https://help.openai.com/zh-hans-cn/articles/20001275-chatgpt-work-%E5%92%8C-codex-%E5%8F%91%E5%B8%83%E8%AF%B4%E6%98%8E)。模型由 Codex 管理。
2. 解压并运行上表中的安装入口。安装包自带 Python。Mac 会打开桌面窗口，Windows 会在默认浏览器中打开本机控制台。
3. 核对控制台里的账号和额度，点击 **启动**。要让新的额度中断自动进入队列，在右上角 **设置** 中勾选 **自动导入额度中断的会话**。

## 哪些会话会继续？

设置里会列出检测到的额度中断。只想接着做某个任务，可以按标题和工作目录找到它，点该行的 **导入**。想让工具持续接管后续中断，就打开自动导入。首次安装时，自动导入和自动调度均默认关闭。

<img src="docs/auto-import.png" width="372" alt="设置中的自动导入开关，以及两个可按会话标题和工作目录逐个导入的候选任务">

## 如何确认已经续上？

| 队列状态 | 此时发生了什么 |
| --- | --- |
| **等待额度** | 会话已登记。工具等待在线额度恢复，并在发送前复核账号和最新一轮的中断原因。 |
| **已排入 Codex** | 桌面端正占用原会话，支持排队的 Codex CLI 已接收继续请求。回执会保存在本机，重启后仍能跟踪。 |
| **已完成** | 工具从本机会话记录确认最新一轮已经结束。 |

把指针移到会话行，点 **查看**，就能看到上次通过哪种方式发送、尝试了几次，以及最近的错误。下图中的请求已经送达，正在等待原会话处理。

<img src="docs/queued-session.png" width="662" alt="展开的会话详情，显示尝试 1 次、cli_queue 已接收续跑消息，并在等待原会话执行">

续跑时电脑需要保持唤醒、联网，并登录同一 Codex 账号。点击 **停止** 可暂停后续调度。若旧版 Codex CLI 缺少排队命令，可更新 Codex，或关闭占用该会话的客户端后再继续。

## 文档与验证

- [使用手册](https://github.com/houzengxun/CodexAutoPilot/blob/main/docs/guide.md)涵盖升级、卸载、数据目录、命令行、源码安装与本地演示。
- [跨平台安装测试](https://github.com/houzengxun/CodexAutoPilot/actions/workflows/test.yml?query=event%3Apush)覆盖 Apple 芯片 Mac、Windows x64 和 Windows ARM64，验证安装、升级保留队列、模拟额度恢复后续跑一次及卸载。
- [发布页](https://github.com/houzengxun/CodexAutoPilot/releases/latest)提供安装包与 SHA256 校验清单。项目采用 [MIT 许可证](LICENSE)。
