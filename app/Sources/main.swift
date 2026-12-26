// Lanes for macOS: a menu bar glyph of tiny lanes, one per machine, each as long as the number of CI jobs running
// there, with the total beside it, and a machine's temperature in red while it runs hot. Click it (or open lanes://toggle) for the charts page that `lanes hub` serves.
// Right-click for Refresh, Open in Browser, Server Address…, update choices and Quit.
import Cocoa
import WebKit

let defaultServer = "http://127.0.0.1:8792/"
let failureShownFor: TimeInterval = 30 * 60      // a failed job puts a red dot by the count for this long
let panelWidth: CGFloat = 460

struct Job: Decodable {
    let state: String?
    let result: String?
    let finished: Double?
}

struct Machine: Decodable {
    let name: String
    let jobs: [Job]
    let hot: String?            // why the hub says it runs hot, such as "CPU 96°C"
}

struct Status: Decodable {
    let running: Int
    let machines: [Machine]
    let recent: [Job]
}

var server: URL {
    let text = UserDefaults.standard.string(forKey: "server") ?? defaultServer
    return URL(string: text.hasSuffix("/") ? text : text + "/") ?? URL(string: defaultServer)!
}

/// Up to four short horizontal lanes, one per machine, as a template image the menu bar tints for light or dark.
func lanesImage(_ counts: [Int]) -> NSImage {
    let rows = Array(counts.prefix(4))
    let lane = rows.count > 3 ? 2.0 : 2.5, gap = rows.count > 3 ? 1.5 : 2.0, width = 16.0
    let height = 16.0
    let total = Double(max(rows.count, 1)) * lane + Double(max(rows.count - 1, 0)) * gap
    let top = Double(max(4, rows.max() ?? 0))
    let image = NSImage(size: NSSize(width: width, height: height), flipped: true) { _ in
        var y = (height - total) / 2
        for count in rows.isEmpty ? [0] : rows {
            let w = count == 0 ? 3.0 : max(5.0, width * Double(count) / top)
            NSColor.black.withAlphaComponent(count == 0 ? 0.4 : 1).setFill()
            NSBezierPath(roundedRect: NSRect(x: 0, y: y, width: w, height: lane), xRadius: lane / 2, yRadius: lane / 2).fill()
            y += lane + gap
        }
        return true
    }
    image.isTemplate = true
    return image
}

/// A borderless panel that can take keys (Esc closes it) without making Lanes the active app.
final class Panel: NSPanel {
    override var canBecomeKey: Bool { true }
}

final class App: NSObject, NSApplicationDelegate, NSWindowDelegate, WKScriptMessageHandler, WKUIDelegate, WKNavigationDelegate {
    var item: NSStatusItem!
    var panel: Panel!
    var web: WKWebView!
    var status: Status?
    var reachable = true
    var pageFailed = false
    var closedAt = Date.distantPast
    var outsideClicks: Any?
    // Updates: only a signed, downloaded copy has a channel; a source build never checks.
    let channel = UpdateChannel(info: Bundle.main.infoDictionary, app: Bundle.main.bundleURL)
    var available: Release?
    var updating = false
    // A downloaded, checked update waiting for the user to step away or quit Lanes (automatic updates, on by default).
    var staged: (release: Release, app: URL, folder: URL)?
    var staging = false
    var lastStageAttempt: Date?

    // Registered before launch finishes, so the lanes:// link that launched the app isn't lost.
    func applicationWillFinishLaunching(_ note: Notification) {
        NSAppleEventManager.shared().setEventHandler(self, andSelector: #selector(openURL(_:reply:)),
                                                     forEventClass: AEEventClass(kInternetEventClass), andEventID: AEEventID(kAEGetURL))
    }

    func applicationDidFinishLaunching(_ note: Notification) {
        item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        item.button?.imagePosition = .imageLeading
        item.button?.target = self
        item.button?.action = #selector(clicked)
        item.button?.sendAction(on: [.leftMouseUp, .rightMouseUp])
        item.button?.setAccessibilityTitle("Lanes")

        let config = WKWebViewConfiguration()
        config.userContentController.add(self, name: "lanes")
        web = WKWebView(frame: NSRect(x: 0, y: 0, width: panelWidth, height: 600), configuration: config)
        web.setValue(false, forKey: "drawsBackground")      // the panel's material shows through
        web.uiDelegate = self
        web.navigationDelegate = self
        web.autoresizingMask = [.width, .height]

        let material = NSVisualEffectView(frame: web.frame)
        material.material = .popover
        material.blendingMode = .behindWindow
        material.state = .active
        material.wantsLayer = true
        material.layer?.cornerRadius = 14
        material.layer?.cornerCurve = .continuous
        material.layer?.masksToBounds = true
        material.layer?.borderWidth = 0.5
        material.layer?.borderColor = NSColor.separatorColor.cgColor
        material.addSubview(web)

        panel = Panel(contentRect: material.frame, styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: true)
        panel.contentView = material
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = true
        panel.level = .popUpMenu
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .transient]
        panel.isReleasedWhenClosed = false
        panel.delegate = self
        loadPage()

        draw()
        fetch()
        Timer.scheduledTimer(withTimeInterval: 5, repeats: true) { [weak self] _ in self?.fetch() }
        if channel != nil {
            checkForUpdate(manual: false)
            Timer.scheduledTimer(withTimeInterval: 3600, repeats: true) { [weak self] _ in self?.checkForUpdate(manual: false) }
            Timer.scheduledTimer(withTimeInterval: 30, repeats: true) { [weak self] _ in self?.updateTick() }
        }
    }

    func loadPage() {
        web.load(URLRequest(url: URL(string: "?in=menubar", relativeTo: server)!))
    }

    // MARK: menu bar glyph

    func fetch() {
        let request = URLRequest(url: URL(string: "status.json", relativeTo: server)!, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 4)
        URLSession.shared.dataTask(with: request) { data, _, _ in
            let decoded = data.flatMap { try? JSONDecoder().decode(Status.self, from: $0) }
            DispatchQueue.main.async {
                self.reachable = decoded != nil
                if let decoded { self.status = decoded }
                self.draw()
            }
        }.resume()
    }

    func draw() {
        guard let button = item.button else { return }
        let machines = status?.machines ?? []
        let counts = machines.map { $0.jobs.filter { ($0.state ?? "running") == "running" }.count }
        button.image = lanesImage(reachable ? counts : [])
        let running = status?.running ?? 0
        let now = Date().timeIntervalSince1970
        let failed = status?.recent.contains { $0.result == "failure" && now - ($0.finished ?? 0) < failureShownFor } ?? false
        let title = NSMutableAttributedString(string: reachable ? " \(running)" : " –", attributes: [
            .font: NSFont.monospacedDigitSystemFont(ofSize: NSFont.systemFontSize, weight: .medium)])
        if failed && reachable {
            title.append(NSAttributedString(string: " ●", attributes: [
                .font: NSFont.systemFont(ofSize: 7), .foregroundColor: NSColor.systemRed, .baselineOffset: 2.5]))
        }
        // A hot machine shows its temperature, so loud fans have an answer before the panel opens.
        let hot = reachable ? machines.filter { $0.hot != nil } : []
        if let first = hot.first, let degrees = first.hot?.range(of: #"\d+°C"#, options: .regularExpression) {
            title.append(NSAttributedString(string: " \(first.hot![degrees])", attributes: [
                .font: NSFont.monospacedDigitSystemFont(ofSize: NSFont.smallSystemFontSize, weight: .semibold),
                .foregroundColor: NSColor.systemRed]))
        }
        if available != nil {
            title.append(NSAttributedString(string: " ↑", attributes: [
                .font: NSFont.systemFont(ofSize: NSFont.smallSystemFontSize, weight: .semibold), .foregroundColor: NSColor.controlAccentColor]))
        }
        button.attributedTitle = title
        if updating {
            button.toolTip = "Updating Lanes…"
            return
        }
        let perMachine = zip(machines.map(\.name), counts).map { "\($0) \($1)" }.joined(separator: ", ")
        let heat = hot.map { "\n\($0.name) is running hot: \($0.hot!)" }.joined()
        button.toolTip = !reachable ? "Lanes: can't reach \(server.absoluteString)"
            : "\(running) CI job\(running == 1 ? "" : "s") running\(perMachine.isEmpty ? "" : " (\(perMachine))")\(failed ? "\nA job failed in the last 30 minutes" : "")\(heat)\(available.map { updateTip($0) } ?? "")"
    }

    func updateTip(_ release: Release) -> String {
        if staged != nil { return "\nLanes \(release.version.text) is downloaded: it installs when you step away or quit Lanes" }
        if AutoUpdate.isEnabled() { return "\nLanes \(release.version.text) is available: it installs automatically" }
        return "\nLanes \(release.version.text) is available: right-click to install"
    }

    // MARK: clicks

    @objc func clicked() {
        if NSApp.currentEvent?.type == .rightMouseUp { return showMenu() }
        toggle()
    }

    func showMenu() {
        let menu = NSMenu()
        if let available {
            menu.addItem(withTitle: "Update to Lanes \(available.version.text)…", action: #selector(installUpdate), keyEquivalent: "").target = self
            menu.addItem(.separator())
        }
        menu.addItem(withTitle: "Refresh", action: #selector(refresh), keyEquivalent: "r").target = self
        menu.addItem(withTitle: "Open in Browser", action: #selector(openInBrowser), keyEquivalent: "o").target = self
        menu.addItem(withTitle: "Server Address…", action: #selector(askServer), keyEquivalent: ",").target = self
        if channel != nil && available == nil {
            menu.addItem(withTitle: "Check for Updates…", action: #selector(checkNow), keyEquivalent: "").target = self
        }
        if channel != nil {
            let auto = menu.addItem(withTitle: "Install Updates Automatically", action: #selector(toggleAutoUpdate), keyEquivalent: "")
            auto.target = self
            auto.state = AutoUpdate.isEnabled() ? .on : .off
        }
        menu.addItem(.separator())
        menu.addItem(withTitle: "Quit Lanes", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        item.menu = menu
        item.button?.performClick(nil)
        item.menu = nil
    }

    func toggle() {
        if panel.isVisible { return close() }
        // The click that closed the panel (outside it) also lands on the glyph; don't reopen at once.
        if Date().timeIntervalSince(closedAt) < 0.3 { return }
        show()
    }

    /// Where the panel's top-center goes. Under the glyph when the click came from the macOS menu bar. Otherwise (a
    /// custom bar pressed the hidden menu bar item through Accessibility, or lanes://toggle came from a hotkey) under
    /// the pointer if it is near the top of a screen, else at the top-right of the pointer's screen.
    func anchor() -> NSPoint {
        let mouse = NSEvent.mouseLocation
        if let event = NSApp.currentEvent, event.type == .leftMouseUp, let button = item.button, let window = button.window,
           window.frame.contains(mouse) {
            let frame = window.convertToScreen(button.convert(button.bounds, to: nil))
            return NSPoint(x: frame.midX, y: frame.minY - 6)
        }
        let screen = NSScreen.screens.first { NSMouseInRect(mouse, $0.frame, false) } ?? NSScreen.main ?? NSScreen.screens[0]
        if mouse.y > screen.frame.maxY - 64 { return NSPoint(x: mouse.x, y: min(mouse.y - 16, screen.frame.maxY - 30)) }
        return NSPoint(x: screen.visibleFrame.maxX - panelWidth / 2 - 12, y: screen.visibleFrame.maxY - 8)
    }

    func show() {
        if pageFailed || web.url == nil { loadPage() }
        place(height: panel.frame.height > 100 ? panel.frame.height : 640)
        panel.orderFrontRegardless()
        panel.makeKey()
        outsideClicks = NSEvent.addGlobalMonitorForEvents(matching: [.leftMouseDown, .rightMouseDown]) { [weak self] _ in self?.close() }
    }

    func place(height wanted: CGFloat, at point: NSPoint? = nil) {
        let top = point ?? (panel.isVisible ? NSPoint(x: panel.frame.midX, y: panel.frame.maxY) : anchor())
        let screen = NSScreen.screens.first { NSMouseInRect(top, $0.frame, false) } ?? NSScreen.main ?? NSScreen.screens[0]
        let room = screen.visibleFrame
        let height = min(wanted, top.y - room.minY - 12)
        var x = top.x - panelWidth / 2
        x = max(room.minX + 8, min(x, room.maxX - panelWidth - 8))
        panel.setFrame(NSRect(x: x, y: top.y - height, width: panelWidth, height: height), display: true)
    }

    func close() {
        guard panel.isVisible else { return }
        panel.orderOut(nil)
        closedAt = Date()
        if let monitor = outsideClicks { NSEvent.removeMonitor(monitor) }
        outsideClicks = nil
    }

    func windowDidResignKey(_ notification: Notification) { close() }

    @objc func openURL(_ event: NSAppleEventDescriptor, reply: NSAppleEventDescriptor) {
        guard let text = event.paramDescriptor(forKeyword: keyDirectObject)?.stringValue, let url = URL(string: text) else { return }
        switch url.host {
        case "show": if !panel.isVisible { show() }
        case "hide": close()
        default: toggle()
        }
    }

    @objc func refresh() {
        fetch()
        loadPage()
    }

    @objc func openInBrowser() { NSWorkspace.shared.open(server) }

    @objc func askServer() {
        let alert = NSAlert()
        alert.messageText = "Lanes server address"
        alert.informativeText = "Where `lanes hub` serves its page. Through an SSH tunnel it is usually \(defaultServer)"
        let field = NSTextField(frame: NSRect(x: 0, y: 0, width: 300, height: 24))
        field.stringValue = server.absoluteString
        alert.accessoryView = field
        alert.addButton(withTitle: "Save")
        alert.addButton(withTitle: "Cancel")
        NSApp.activate(ignoringOtherApps: true)
        guard alert.runModal() == .alertFirstButtonReturn else { return }
        let typed = field.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        let text = typed.contains("://") ? typed : "http://" + typed
        guard let url = URL(string: text), let scheme = url.scheme?.lowercased(), scheme == "http" || scheme == "https",
              let host = url.host, !host.isEmpty, url.user == nil else { return }
        UserDefaults.standard.set(text, forKey: "server")
        refresh()
    }

    // MARK: updates

    /// Asks GitHub for a newer release, at most once a day unless `manual`. The ask is counted even when it fails.
    func checkForUpdate(manual: Bool) {
        guard let channel else { return }
        let last = UserDefaults.standard.double(forKey: "updateCheckedAt")
        guard manual || Date().timeIntervalSince1970 - last >= Updater.checkInterval else { return }
        UserDefaults.standard.set(Date().timeIntervalSince1970, forKey: "updateCheckedAt")
        Task { @MainActor in
            do {
                self.available = try await Updater.check(channel)
            } catch {       // offline, or GitHub refused: an update found earlier stays
                let reason = (error as? UpdateError)?.description ?? error.localizedDescription
                if manual { self.say("Couldn't update Lanes", "\(reason)\n\nThe installed copy was not changed.") }
                return
            }
            self.draw()
            self.stageIfNeeded()
            if manual { self.available == nil ? self.say("Lanes \(channel.current.text) is up to date.") : self.installUpdate() }
        }
    }

    @objc func checkNow() { checkForUpdate(manual: true) }

    @objc func installUpdate() {
        guard let channel, let release = available, !updating else { return }
        let alert = NSAlert()
        alert.messageText = "Update to Lanes \(release.version.text)?"
        alert.informativeText = "Lanes downloads it, checks that the same developer signed it and Apple notarized it, then restarts."
        alert.addButton(withTitle: "Update")
        alert.addButton(withTitle: "Later")
        NSApp.activate(ignoringOtherApps: true)
        guard alert.runModal() == .alertFirstButtonReturn else { return }
        updating = true
        draw()
        Task { @MainActor in
            defer { self.updating = false }
            var folder = FileManager.default.temporaryDirectory.appendingPathComponent("lanes-update-\(UUID().uuidString)")
            do {
                let app: URL
                if let staged = self.staged, staged.release == release {
                    folder = staged.folder
                    try await Updater.verify(staged.app, channel: channel)
                    app = staged.app
                } else {
                    try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
                    app = try await Updater.download(release, channel: channel, into: folder)
                }
                try Updater.install(app, over: channel.app)
                self.staged = nil
                try? FileManager.default.removeItem(at: folder)
                await self.relaunch()
            } catch {
                try? FileManager.default.removeItem(at: folder)
                self.staged = nil
                self.say("Couldn't update Lanes", "\(error)\n\nThe installed copy was not changed.")
            }
        }
    }

    /// LaunchServices starts the new copy on its own, so it outlives this one even under launchd.
    func relaunch() async {
        guard let channel else { return }
        _ = await runCommand("/usr/bin/open", ["-n", channel.app.path], timeout: 30)
        try? await Task.sleep(nanoseconds: 700_000_000)
        NSApp.terminate(nil)
    }

    // MARK: automatic updates
    // Industry pattern (as in Sparkle): check in the background, download and verify without a word, install when the
    // user is away or at the next quit. Nothing asks, nothing interrupts. Off with the "Install Updates Automatically"
    // menu item; then updates come only from "Check for Updates…" / "Update to Lanes X…".

    @objc func toggleAutoUpdate() {
        let on = !AutoUpdate.isEnabled()
        AutoUpdate.setEnabled(on)
        lastStageAttempt = nil
        if on { stageIfNeeded() } else { discardStaged() }
        draw()
    }

    func discardStaged() {
        if let staged { try? FileManager.default.removeItem(at: staged.folder) }
        staged = nil
    }

    func updateTick() {
        installStagedIfIdle()
        stageIfNeeded()
    }

    /// Downloads and checks the available update in the background. A failure is logged and retried in an hour.
    func stageIfNeeded() {
        guard let channel, let release = available,
              AutoUpdate.shouldStage(enabled: AutoUpdate.isEnabled(), haveStaged: staged != nil, busy: staging || updating,
                                     lastAttempt: lastStageAttempt) else { return }
        staging = true
        lastStageAttempt = Date()
        Task { @MainActor in
            defer { self.staging = false }
            let folder = FileManager.default.temporaryDirectory.appendingPathComponent("lanes-update-\(UUID().uuidString)")
            do {
                try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
                let app = try await Updater.download(release, channel: channel, into: folder)
                guard AutoUpdate.isEnabled(), self.available == release else {
                    try? FileManager.default.removeItem(at: folder)
                    return
                }
                self.staged = (release, app, folder)
                self.draw()
                self.installStagedIfIdle()
            } catch {
                try? FileManager.default.removeItem(at: folder)
                NSLog("Lanes: background update to \(release.version.text) failed: \(error)")
            }
        }
    }

    func userIsAway(installing: Bool) -> Bool {
        let idle = CGEventSource.secondsSinceLastEventType(.combinedSessionState, eventType: CGEventType(rawValue: ~0)!)
        return AutoUpdate.readyToInstall(panelVisible: panel.isVisible, installing: installing, idleFor: idle)
    }

    /// Installs the staged update and restarts, but only when the panel is closed and the user has been away.
    func installStagedIfIdle() {
        guard let channel, let staged, AutoUpdate.isEnabled() else { return }
        guard userIsAway(installing: updating) else { return }
        updating = true
        Task { @MainActor in
            defer { self.updating = false }
            do {
                try await Updater.verify(staged.app, channel: channel)
                // Verifying takes seconds; if the user came back meanwhile, keep the update staged for the next quiet moment.
                guard self.userIsAway(installing: false) else { return }
                try Updater.install(staged.app, over: channel.app)
                self.staged = nil
                try? FileManager.default.removeItem(at: staged.folder)
                await self.relaunch()
            } catch {
                NSLog("Lanes: background update to \(staged.release.version.text) failed: \(error)")
                self.discardStaged()
            }
        }
    }

    /// Quitting is the other moment an update may install: no restart, so the next launch is the new version.
    func applicationWillTerminate(_ note: Notification) {
        guard let channel, let staged, !updating, AutoUpdate.isEnabled() else { return }
        let verified = Flag()
        let done = DispatchSemaphore(value: 0)
        Task.detached {
            if (try? await Updater.verify(staged.app, channel: channel)) != nil { verified.set() }
            done.signal()
        }
        if done.wait(timeout: .now() + 15) == .success, verified.isSet { try? Updater.install(staged.app, over: channel.app) }
        try? FileManager.default.removeItem(at: staged.folder)
    }

    func say(_ title: String, _ detail: String = "") {
        let alert = NSAlert()
        alert.messageText = title
        alert.informativeText = detail
        NSApp.activate(ignoringOtherApps: true)
        alert.runModal()
    }

    // MARK: the page

    /// The page reports its height (the panel fits it) and asks to close on Esc.
    func userContentController(_ controller: WKUserContentController, didReceive message: WKScriptMessage) {
        guard let body = message.body as? [String: Any] else { return }
        if body["close"] != nil { close() }
        if let height = body["height"] as? Double, abs(panel.frame.height - CGFloat(height)) > 2 {
            if panel.isVisible { place(height: CGFloat(height)) } else { panel.setContentSize(NSSize(width: panelWidth, height: CGFloat(height))) }
        }
    }

    // Links (a job's GitHub page) open in the default browser, never inside the panel. Only web links: the page's
    // data comes from agents and sources, so anything else (file:, other apps' schemes) is ignored.
    func openWebLink(_ url: URL?) {
        guard let url, ["http", "https"].contains(url.scheme?.lowercased() ?? "") else { return }
        NSWorkspace.shared.open(url)
        close()
    }

    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                 for action: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        openWebLink(action.request.url)
        return nil
    }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping @MainActor (WKNavigationActionPolicy) -> Void) {
        if action.navigationType == .linkActivated, let url = action.request.url, url.host != server.host {
            openWebLink(url)
            decisionHandler(.cancel)
        } else {
            decisionHandler(.allow)
        }
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        if webView.url?.scheme?.hasPrefix("http") == true { pageFailed = false }    // not the error page
    }
    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        if (error as NSError).code == NSURLErrorCancelled { return }     // a newer load replaced this one
        pageFailed = true
        let address = server.absoluteString.replacingOccurrences(of: "&", with: "&amp;").replacingOccurrences(of: "<", with: "&lt;")
        webView.loadHTMLString("""
            <body style="font:13px -apple-system;color:#888;text-align:center;padding:48px 24px;margin:0">
            <b style="color:CanvasText;display:block;margin-bottom:6px">Can't reach the Lanes hub</b>
            Nothing answers at \(address).<br>Is <code>lanes hub</code> running, and the tunnel to it up?
            <script>webkit.messageHandlers.lanes.postMessage({height: document.documentElement.scrollHeight})</script>
            </body>
            """, baseURL: nil)
    }
}

/// A flag set from another thread, read after it has finished.
final class Flag: @unchecked Sendable {
    private let lock = NSLock()
    private var value = false
    func set() { lock.lock(); value = true; lock.unlock() }
    var isSet: Bool { lock.lock(); defer { lock.unlock() }; return value }
}

let app = NSApplication.shared
let delegate = App()
app.delegate = delegate
app.setActivationPolicy(.accessory)
app.run()
