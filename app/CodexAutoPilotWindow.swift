// CodexAutoPilot 桌面壳：把本机守护进程的 Web 控制台包成一个原生 macOS 窗口。
// 无第三方依赖，WKWebView 直接加载 http://127.0.0.1:8787。
// 关键行为：连不上守护进程时先尝试 launchctl kickstart / bin/cap daemon start，
// 期间显示说明页并每 2s 自动重试，起来后自动跳转，不需要用户动手。

import Cocoa
import WebKit

let DEFAULT_BASE = "http://127.0.0.1:8787"

final class AppDelegate: NSObject, NSApplicationDelegate, WKNavigationDelegate, WKUIDelegate {
    var window: NSWindow!
    var webView: WKWebView!
    var baseURL: URL = URL(string: DEFAULT_BASE)!
    var projectDir: String = ""
    var booting = false
    var retryTimer: Timer?
    var navGuard = false

    // MARK: - 生命周期

    func applicationDidFinishLaunching(_ note: Notification) {
        let plist = NSHomeDirectory() + "/Library/LaunchAgents/dev.local.codexautopilot.plist"
        projectDir = NSDictionary(contentsOfFile: plist)?["WorkingDirectory"] as? String ?? ""

        buildMenu()
        buildWindow()
        boot()
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        if !flag { window.makeKeyAndOrderFront(nil) }
        return true
    }

    // MARK: - 界面

    func buildWindow() {
        let cfg = WKWebViewConfiguration()
        cfg.websiteDataStore = .default()
        cfg.preferences.setValue(true, forKey: "developerExtrasEnabled")

        webView = WKWebView(frame: .zero, configuration: cfg)
        webView.navigationDelegate = self
        webView.uiDelegate = self
        webView.allowsBackForwardNavigationGestures = false
        webView.setValue(false, forKey: "drawsBackground")

        window = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 1280, height: 880),
            styleMask: [.titled, .closable, .miniaturizable, .resizable, .fullSizeContentView],
            backing: .buffered,
            defer: false
        )
        window.title = "CodexAutoPilot"
        window.titlebarAppearsTransparent = true
        window.titleVisibility = .hidden
        window.backgroundColor = NSColor(calibratedRed: 0.043, green: 0.055, blue: 0.075, alpha: 1)
        window.appearance = NSAppearance(named: .darkAqua)
        window.minSize = NSSize(width: 960, height: 620)
        window.contentView = webView
        window.center()
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    func buildMenu() {
        let main = NSMenu()

        let appItem = NSMenuItem()
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "关于 CodexAutoPilot", action: #selector(showAbout), keyEquivalent: "")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "刷新界面", action: #selector(reload), keyEquivalent: "r")
        appMenu.addItem(withTitle: "在浏览器中打开", action: #selector(openInBrowser), keyEquivalent: "o")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "隐藏 CodexAutoPilot", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "退出 CodexAutoPilot", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        appItem.submenu = appMenu
        main.addItem(appItem)

        // 编辑菜单：让输入框里的复制粘贴走标准 responder 链
        let editItem = NSMenuItem()
        let editMenu = NSMenu(title: "编辑")
        editMenu.addItem(withTitle: "撤销", action: Selector(("undo:")), keyEquivalent: "z")
        editMenu.addItem(withTitle: "重做", action: Selector(("redo:")), keyEquivalent: "Z")
        editMenu.addItem(.separator())
        editMenu.addItem(withTitle: "剪切", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        editMenu.addItem(withTitle: "拷贝", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: "粘贴", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenu.addItem(withTitle: "全选", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editItem.submenu = editMenu
        main.addItem(editItem)

        let winItem = NSMenuItem()
        let winMenu = NSMenu(title: "窗口")
        winMenu.addItem(withTitle: "最小化", action: #selector(NSWindow.miniaturize(_:)), keyEquivalent: "m")
        winMenu.addItem(withTitle: "缩放", action: #selector(NSWindow.zoom(_:)), keyEquivalent: "")
        winItem.submenu = winMenu
        main.addItem(winItem)

        NSApp.mainMenu = main
    }

    // MARK: - 启动 / 守护进程探测

    /// 用 /api/health 探活，1.2s 超时，避免守护进程不在时界面干等。
    func health(_ done: @escaping (Bool, String) -> Void) {
        let portFile = NSHomeDirectory() + "/Library/Application Support/CodexAutoPilot/web-port"
        if let raw = try? String(contentsOfFile: portFile, encoding: .utf8),
           let port = UInt16(raw.trimmingCharacters(in: .whitespacesAndNewlines)), port > 0,
           let url = URL(string: "http://127.0.0.1:\(port)") { baseURL = url }
        var req = URLRequest(url: baseURL.appendingPathComponent("api/health"))
        req.timeoutInterval = 1.2
        req.cachePolicy = .reloadIgnoringLocalCacheData
        URLSession.shared.dataTask(with: req) { data, _, err in
            if let err = err { done(false, err.localizedDescription); return }
            guard let data = data, let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
                done(false, "守护进程返回了无法解析的响应"); return
            }
            let running = (obj["running"] as? Bool) ?? false
            let pid = (obj["pid"] as? Int).map(String.init) ?? "-"
            done(running && obj["app"] as? String == "CodexAutoPilot", "pid \(pid)")
        }.resume()
    }

    func boot() {
        guard !booting else { return }
        booting = true
        showBootPage("正在连接本机守护进程 …")
        health { ok, detail in
            DispatchQueue.main.async {
                if ok {
                    self.booting = false
                    self.loadConsole()
                } else {
                    self.startDaemonNote = detail
                    self.tryStartDaemon()
                    self.waitForDaemon(deadline: Date().addingTimeInterval(60))
                }
            }
        }
    }

    var startDaemonNote: String = ""
    var lastStartAttempt = Date(timeIntervalSince1970: 0)

    func loadConsole() {
        retryTimer?.invalidate(); retryTimer = nil
        navGuard = false
        webView.load(URLRequest(url: baseURL, cachePolicy: .reloadIgnoringLocalCacheData))
    }

    /// 拉起守护进程：launchd 优先（快、状态一致），plist 没加载就 bootstrap，
    /// 最后才退回 bin/cap（并给它补上 GUI 环境缺失的 PATH）。
    func tryStartDaemon() {
        let uid = getuid()
        let label = "dev.local.codexautopilot"
        let domain = "gui/\(uid)"
        let plist = (NSHomeDirectory() as NSString)
            .appendingPathComponent("Library/LaunchAgents/\(label).plist")

        let kick = {
            self.runLaunchctl(["kickstart", "\(domain)/\(label)"]) { _ in }
        }
        if FileManager.default.fileExists(atPath: plist) {
            // 已加载时 bootstrap 会报 "service already loaded"，无害
            runLaunchctl(["bootstrap", domain, plist]) { _ in kick() }
        } else {
            kick()
        }

        // 兜底：10s 后还没起来就走 CLI（带完整 PATH，避免命中系统 python3.9）
        DispatchQueue.main.asyncAfter(deadline: .now() + 6) {
            self.health { ok, _ in
                guard !ok else { return }
                guard !self.projectDir.isEmpty else { return }
                let cap = self.projectDir + "/bin/cap"
                guard FileManager.default.isExecutableFile(atPath: cap) else { return }
                self.runProcess(cap, ["daemon", "start"], killAfter: 12) { _ in }
            }
        }
    }

    func runLaunchctl(_ args: [String], done: @escaping (Bool) -> Void) {
        runProcess("/bin/launchctl", args) { code in done(code == 0) }
    }

    func runProcess(_ path: String, _ args: [String], killAfter: Double? = nil,
                    done: @escaping (Int32) -> Void) {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: path)
        p.arguments = args
        p.standardOutput = FileHandle.nullDevice
        p.standardError = FileHandle.nullDevice
        p.terminationHandler = { proc in DispatchQueue.main.async { done(proc.terminationStatus) } }
        // GUI 进程的 PATH 只有 /usr/bin:/bin:...，补上 Homebrew，子命令才能找到 python3.14
        var env = ProcessInfo.processInfo.environment
        let extra = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
        env["PATH"] = extra + ":" + (env["PATH"] ?? "")
        p.environment = env
        do { try p.run() } catch { DispatchQueue.main.async { done(-1) }; return }
        // 子命令可能卡在 launchctl 上：到点就收掉，界面自己探活就够了
        if let limit = killAfter {
            DispatchQueue.main.asyncAfter(deadline: .now() + limit) {
                if p.isRunning {
                    p.terminate()
                    DispatchQueue.main.asyncAfter(deadline: .now() + 2) {
                        if p.isRunning { kill(p.processIdentifier, SIGKILL) }
                    }
                }
            }
        }
    }

    /// 起来之前每 2s 探活；超时后保留手动重试按钮但继续低频重试。
    func waitForDaemon(deadline: Date) {
        retryTimer?.invalidate()
        retryTimer = Timer.scheduledTimer(withTimeInterval: 2.0, repeats: true) { timer in
            self.health { ok, detail in
                DispatchQueue.main.async {
                    if ok {
                        timer.invalidate(); self.retryTimer = nil
                        self.booting = false
                        self.loadConsole()
                    } else if Date() > deadline {
                        timer.invalidate(); self.retryTimer = nil
                        self.booting = false
                        self.showErrorPage(detail)
                    } else {
                        self.updateBootPage()
                    }
                }
            }
        }
    }

    // MARK: - 内嵌说明页

    func themeHead() -> String {
        """
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <style>
          :root { color-scheme: dark; }
          html,body { margin:0; height:100%; background:#0b0e13; color:#e6edf7;
            font:15px/1.65 -apple-system, "SF Pro Text", "PingFang SC", sans-serif; }
          .wrap { max-width:640px; margin:0 auto; padding:96px 32px; }
          .logo { display:flex; align-items:center; gap:12px; margin-bottom:34px; }
          .dot { width:10px; height:10px; border-radius:50%; background:#f0a24b;
            box-shadow:0 0 0 4px rgba(240,162,75,.16); animation:pulse 1.6s ease-in-out infinite; }
          @keyframes pulse { 50% { opacity:.35 } }
          h1 { font-size:22px; font-weight:600; margin:0 0 10px; letter-spacing:.2px; }
          p { color:#9aa7bb; margin:0 0 14px; }
          code { background:#151b26; border:1px solid #202a3a; border-radius:6px;
            padding:2px 6px; font-family:"SF Mono", ui-monospace, monospace; font-size:13px; color:#cbd6ea; }
          pre { background:#0f141d; border:1px solid #1c2532; border-radius:10px;
            padding:16px 18px; overflow:auto; font-family:"SF Mono", ui-monospace, monospace;
            font-size:12.5px; line-height:1.7; color:#b7c4d8; }
          .btn { display:inline-block; margin-top:22px; padding:9px 18px; border-radius:9px;
            background:#1d2735; border:1px solid #2b3a4f; color:#e6edf7; text-decoration:none; font-size:14px; }
          .btn:hover { background:#243044; }
          .hint { margin-top:28px; font-size:13px; color:#6f7d92; }
        </style>
        """
    }

    func showBootPage(_ text: String) {
        let html = """
        <!doctype html><html><head>\(themeHead())<title>启动中</title></head><body><div class="wrap">
        <div class="logo"><span class="dot"></span><strong>CodexAutoPilot</strong></div>
        <h1>\(text)</h1>
        <p>守护进程地址 <code>\(baseURL.absoluteString)</code>，正在拉起。</p>
        <div class="hint" id="tip">正常 2–4 秒；守护进程没在跑时会自动拉起，最长约 30 秒。</div>
        </div></body></html>
        """
        webView.loadHTMLString(html, baseURL: baseURL)
    }

    func updateBootPage() {
        guard !navGuard else { return }
        let js = "document.getElementById('tip').textContent = '仍在等待守护进程响应 …'"
        webView.evaluateJavaScript(js, completionHandler: nil)
    }

    func showErrorPage(_ detail: String) {
        navGuard = true
        let escaped = detail
            .replacingOccurrences(of: "&", with: "&amp;")
            .replacingOccurrences(of: "<", with: "&lt;")
        let commands = "在源码目录运行 ./bin/cap daemon status 和 ./bin/cap daemon start"
        let html = """
        <!doctype html><html><head>\(themeHead())<title>连不上守护进程</title></head><body><div class="wrap">
        <div class="logo"><span class="dot"></span><strong>CodexAutoPilot</strong></div>
        <h1>守护进程没有响应</h1>
        <p>界面壳已经起来了，但 <code>\(baseURL.absoluteString)</code> 连不上：\(escaped)</p>
        <p>在终端里手动确认一下：</p>
        <pre>\(commands)</pre>
        <p class="hint">修好后点下面的按钮，或直接用 ⌘R 刷新；窗口也会每 5 秒自己重试一次。</p>
        <a class="btn" href="\(baseURL.absoluteString)">重试连接</a>
        </div></body></html>
        """
        webView.loadHTMLString(html, baseURL: baseURL)

        // 停留在错误页时也持续后台重试，守护进程一起来就自动接管
        retryTimer?.invalidate()
        lastStartAttempt = Date()
        retryTimer = Timer.scheduledTimer(withTimeInterval: 5.0, repeats: true) { timer in
            if Date().timeIntervalSince(self.lastStartAttempt) > 15 {
                self.lastStartAttempt = Date()
                self.tryStartDaemon()
            }
            self.health { ok, _ in
                if ok {
                    DispatchQueue.main.async {
                        timer.invalidate(); self.retryTimer = nil
                        self.navGuard = false
                        self.loadConsole()
                    }
                }
            }
        }
    }

    // MARK: - 菜单动作

    @objc func reload() {
        if navGuard { boot() } else { webView.reloadFromOrigin() }
    }

    @objc func openInBrowser() {
        NSWorkspace.shared.open(baseURL)
    }

    @objc func showAbout() {
        let alert = NSAlert()
        alert.messageText = "CodexAutoPilot"
        alert.informativeText = "Codex 额度续跑管家 \(Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? "")\n\n"
            + "控制台：\(baseURL.absoluteString)\n"
            + "数据目录：~/Library/Application Support/CodexAutoPilot\n\n"
            + "只读额度、只续跑额度中断的会话；不购买额度、不切换账号。"
        alert.addButton(withTitle: "好")
        alert.runModal()
    }

    // MARK: - WKNavigationDelegate

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        guard !navGuard else { return }
        showErrorPage(error.localizedDescription)
        retryTimer?.invalidate()
        lastStartAttempt = Date()
        retryTimer = Timer.scheduledTimer(withTimeInterval: 5.0, repeats: true) { timer in
            if Date().timeIntervalSince(self.lastStartAttempt) > 15 {
                self.lastStartAttempt = Date()
                self.tryStartDaemon()
            }
            self.health { ok, _ in
                if ok {
                    DispatchQueue.main.async {
                        timer.invalidate(); self.retryTimer = nil
                        self.navGuard = false
                        self.loadConsole()
                    }
                }
            }
        }
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        if (error as NSError).code == NSURLErrorCancelled { return }
    }

    // 允许 target=_blank 之类在同窗口打开，避免弹空白窗
    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                 for navigationAction: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        if let url = navigationAction.request.url { NSWorkspace.shared.open(url) }
        return nil
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.regular)
app.run()
