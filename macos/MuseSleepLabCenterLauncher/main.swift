import AppKit
import CoreBluetooth
import Darwin
import Foundation

final class AppDelegate: NSObject, NSApplicationDelegate, CBCentralManagerDelegate, URLSessionTaskDelegate {
    private var window: NSWindow!
    private var statusLabel: NSTextField!
    private var logView: NSTextView!
    private var bluetoothManager: CBCentralManager?
    private var serverProcess: Process?
    private var browserOpened = false
    private var backendURL: URL?
    private var childOutputBuffer = Data()
    private var startupFailed = false
    private var selfTestCompleted = false
    private var selfTestResult: (success: Bool, detail: String)?
    private var shutdownInProgress = false
    private let backendURLPrefix = "MUSE_SLEEP_LAB_URL="
    private let bundledRootMarker = "__BUNDLE_RESOURCE_ROOT__"
    private lazy var httpSession = URLSession(configuration: .ephemeral, delegate: self, delegateQueue: nil)

    func applicationDidFinishLaunching(_ notification: Notification) {
        buildWindow()
        appendLog("Starting Muse Sleep Lab Center...")
        if !isLauncherSelfTest {
            bluetoothManager = CBCentralManager(delegate: self, queue: .main)
        }
        startServer()
    }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        guard let process = serverProcess, process.isRunning else {
            completeLauncherSelfTestAfterShutdown()
            return .terminateNow
        }
        if shutdownInProgress { return .terminateCancel }
        shutdownInProgress = true
        statusLabel.stringValue = "Stopping server safely..."
        appendLog("Waiting for the backend to finish active work and release local data.")
        let processIdentifier = process.processIdentifier
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            self?.requestBackendShutdown(process)
            // Reap the exact child without a hard deadline. Repeating the
            // graceful signal closes the narrow race where SIGTERM arrives
            // while Python is transitioning into its server loop.
            var status: Int32 = 0
            while true {
                let result = Darwin.waitpid(processIdentifier, &status, WNOHANG)
                if result == processIdentifier || (result == -1 && errno != EINTR) { break }
                if result == 0 { _ = Darwin.kill(processIdentifier, SIGTERM) }
                Thread.sleep(forTimeInterval: 0.5)
            }
            DispatchQueue.main.async {
                guard let self else { return }
                self.completeLauncherSelfTestAfterShutdown()
                NSApp.terminate(nil)
            }
        }
        return .terminateCancel
    }

    private func requestBackendShutdown(_ process: Process) {
        guard let backendURL,
              var components = URLComponents(url: backendURL, resolvingAgainstBaseURL: false) else {
            _ = Darwin.kill(process.processIdentifier, SIGTERM)
            return
        }
        components.path = "/api/shutdown"
        guard let url = components.url else {
            _ = Darwin.kill(process.processIdentifier, SIGTERM)
            return
        }
        var request = URLRequest(url: url)
        request.httpMethod = "POST"
        request.httpBody = Data("{}".utf8)
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        httpSession.dataTask(with: request) { [weak self] _, response, _ in
            guard (response as? HTTPURLResponse)?.statusCode != 202 else { return }
            _ = Darwin.kill(process.processIdentifier, SIGTERM)
            DispatchQueue.main.async {
                self?.appendLog("Authenticated shutdown request failed; waiting for graceful signal handling.")
            }
        }.resume()
    }

    func centralManagerDidUpdateState(_ central: CBCentralManager) {
        let status: String
        switch central.state {
        case .poweredOn:
            status = "Bluetooth ready"
        case .poweredOff:
            status = "Bluetooth is off"
        case .unauthorized:
            status = "Bluetooth permission denied"
        case .unsupported:
            status = "Bluetooth unsupported"
        case .resetting:
            status = "Bluetooth resetting"
        case .unknown:
            status = "Bluetooth status unknown"
        @unknown default:
            status = "Bluetooth status changed"
        }
        appendLog(status)
    }

    private func buildWindow() {
        let frame = NSRect(x: 0, y: 0, width: 620, height: 420)
        window = NSWindow(
            contentRect: frame,
            styleMask: [.titled, .closable, .miniaturizable],
            backing: .buffered,
            defer: false
        )
        window.title = "Muse Sleep Lab Center"
        window.center()

        let content = NSView(frame: frame)
        window.contentView = content

        statusLabel = NSTextField(labelWithString: "Preparing local server...")
        statusLabel.font = .systemFont(ofSize: 18, weight: .semibold)
        statusLabel.frame = NSRect(x: 24, y: 362, width: 560, height: 28)
        content.addSubview(statusLabel)

        let hint = NSTextField(labelWithString: "This launcher owns the macOS Bluetooth permission context and opens the local web UI.")
        hint.textColor = .secondaryLabelColor
        hint.frame = NSRect(x: 24, y: 334, width: 560, height: 22)
        content.addSubview(hint)

        let scroll = NSScrollView(frame: NSRect(x: 24, y: 24, width: 572, height: 292))
        scroll.borderType = .bezelBorder
        scroll.hasVerticalScroller = true
        logView = NSTextView(frame: scroll.bounds)
        logView.isEditable = false
        logView.font = .monospacedSystemFont(ofSize: 12, weight: .regular)
        scroll.documentView = logView
        content.addSubview(scroll)

        if isLauncherSelfTest {
            window.orderOut(nil)
        } else {
            window.makeKeyAndOrderFront(nil)
            NSApp.activate(ignoringOtherApps: true)
        }
    }

    private func startServer() {
        guard serverProcess == nil else { return }
        let root = projectRoot()
        let python = pythonPath(root: root)
        let bundled = isBundledDistribution
        let process = Process()
        process.executableURL = URL(fileURLWithPath: python)
        process.currentDirectoryURL = URL(fileURLWithPath: root)
        process.arguments = bundled
            ? ["-u", "-m", "scripts.run_lab_center", "--allow-port-fallback"]
            : ["-u", "scripts/run_lab_center.py", "--allow-port-fallback"]
        process.environment = processEnvironment(bundled: bundled, root: root)

        let pipe = Pipe()
        process.standardOutput = pipe
        process.standardError = pipe
        pipe.fileHandleForReading.readabilityHandler = { [weak self] handle in
            let data = handle.availableData
            guard !data.isEmpty else { return }
            DispatchQueue.main.async { self?.consumeChildOutput(data) }
        }
        process.terminationHandler = { [weak self] terminated in
            DispatchQueue.main.async {
                guard let self else { return }
                if self.shutdownInProgress { return }
                guard !self.startupFailed, !self.selfTestCompleted else { return }
                if self.backendURL == nil {
                    self.startupFailed = true
                    self.statusLabel.stringValue = "Backend exited before startup"
                } else {
                    self.statusLabel.stringValue = "Server stopped"
                }
                self.appendLog("Server exited with status \(terminated.terminationStatus)")
                self.finishLauncherSelfTest(success: false, detail: "backend exited before the readiness check")
            }
        }

        do {
            try process.run()
            serverProcess = process
            statusLabel.stringValue = "Server starting..."
            appendLog(bundled ? "Launched embedded backend runtime" : "Launched backend with \(python)")
            DispatchQueue.main.asyncAfter(deadline: .now() + 30) { [weak self] in
                guard let self, self.backendURL == nil, !self.startupFailed else { return }
                self.startupFailed = true
                self.statusLabel.stringValue = "Backend did not report a valid URL"
                self.appendLog("Backend startup timed out before reporting its loopback URL.")
                if process.isRunning { process.terminate() }
                self.finishLauncherSelfTest(success: false, detail: "backend URL timeout")
            }
        } catch {
            startupFailed = true
            statusLabel.stringValue = "Could not start server"
            appendLog("Launch failed: \(error.localizedDescription)")
            finishLauncherSelfTest(success: false, detail: "backend process launch failed")
        }
    }

    private func pollServer(attempt: Int = 0) {
        guard attempt < 60 else {
            startupFailed = true
            statusLabel.stringValue = "Server did not become ready"
            appendLog("Backend did not pass the authenticated Muse readiness check.")
            if let process = serverProcess, process.isRunning { process.terminate() }
            finishLauncherSelfTest(success: false, detail: "authenticated readiness timeout")
            return
        }
        guard !startupFailed else { return }
        guard let backendURL else {
            retryPoll(attempt: attempt)
            return
        }
        // The root document establishes the per-launch token cookie. The API
        // probe immediately after it verifies that the same session can use
        // the authenticated local path before opening the browser.
        let url = backendURL
        httpSession.dataTask(with: url) { [weak self] _, response, _ in
            DispatchQueue.main.async {
                if let http = response as? HTTPURLResponse,
                   http.statusCode == 200,
                   http.url == url {
                    self?.pollAuthenticatedAPI(attempt: attempt)
                } else {
                    self?.retryPoll(attempt: attempt)
                }
            }
        }.resume()
    }

    private func pollAuthenticatedAPI(attempt: Int) {
        guard let backendURL,
              var components = URLComponents(url: backendURL, resolvingAgainstBaseURL: false) else {
            retryPoll(attempt: attempt)
            return
        }
        components.path = "/api/preflight"
        guard let url = components.url else { retryPoll(attempt: attempt); return }
        httpSession.dataTask(with: url) { [weak self] data, response, _ in
            DispatchQueue.main.async {
                if let http = response as? HTTPURLResponse,
                   http.statusCode == 200,
                   http.url == url,
                   self?.isMusePreflight(data) == true {
                    self?.statusLabel.stringValue = "Server ready"
                    self?.appendLog("Web UI ready at \(backendURL.absoluteString)")
                    if self?.isLauncherSelfTest == true {
                        self?.finishLauncherSelfTest(success: true, detail: "authenticated readiness passed")
                    } else {
                        self?.openBrowserOnce()
                    }
                } else {
                    self?.retryPoll(attempt: attempt)
                }
            }
        }.resume()
    }

    private func retryPoll(attempt: Int) {
        guard !startupFailed else { return }
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) { [weak self] in
            self?.pollServer(attempt: attempt + 1)
        }
    }

    private func openBrowserOnce() {
        guard !browserOpened, let backendURL else { return }
        browserOpened = true
        NSWorkspace.shared.open(backendURL)
    }

    private var isLauncherSelfTest: Bool {
        ProcessInfo.processInfo.environment["MUSE_SLEEP_LAB_LAUNCHER_SELF_TEST"] == "1"
    }

    private func finishLauncherSelfTest(success: Bool, detail: String) {
        guard isLauncherSelfTest, !selfTestCompleted, selfTestResult == nil else { return }
        selfTestResult = (success, detail)
        DispatchQueue.main.async { NSApp.terminate(nil) }
    }

    private func completeLauncherSelfTestAfterShutdown() {
        guard isLauncherSelfTest, !selfTestCompleted, let requested = selfTestResult else { return }
        selfTestCompleted = true
        let success = requested.success
        let detail = requested.detail
        let result = success ? "ok" : "failed"
        let line = "MUSE_SLEEP_LAB_LAUNCHER_SELF_TEST=\(result) \(detail)\n"
        if let payload = line.data(using: .utf8) {
            (success ? FileHandle.standardOutput : FileHandle.standardError).write(payload)
        }
    }

    private func consumeChildOutput(_ data: Data) {
        childOutputBuffer.append(data)
        while let newline = childOutputBuffer.firstIndex(of: 10) {
            let lineData = childOutputBuffer.prefix(upTo: newline)
            childOutputBuffer.removeSubrange(...newline)
            guard var line = String(data: lineData, encoding: .utf8) else {
                startupFailed = true
                statusLabel.stringValue = "Backend reported invalid output"
                appendLog("Backend emitted invalid UTF-8 output.")
                if let process = serverProcess, process.isRunning { process.terminate() }
                continue
            }
            if line.last == "\r" { line.removeLast() }
            appendLog(line)
            guard line.hasPrefix(backendURLPrefix), backendURL == nil else { continue }
            let candidate = String(line.dropFirst(backendURLPrefix.count))
            guard let url = validatedBackendURL(candidate) else {
                startupFailed = true
                statusLabel.stringValue = "Backend reported an invalid URL"
                appendLog("Backend URL must be http://127.0.0.1:<nonzero port>.")
                if let process = serverProcess, process.isRunning { process.terminate() }
                continue
            }
            backendURL = url
            pollServer()
        }
    }

    private func validatedBackendURL(_ value: String) -> URL? {
        guard let components = URLComponents(string: value),
              components.scheme == "http",
              components.host == "127.0.0.1",
              let port = components.port, port > 0,
              components.user == nil, components.password == nil,
              components.path.isEmpty || components.path == "/",
              components.query == nil, components.fragment == nil else { return nil }
        var normalized = components
        normalized.path = "/"
        return normalized.url
    }

    private func isMusePreflight(_ data: Data?) -> Bool {
        guard let data,
              let root = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let preflight = root["preflight"] as? [String: Any],
              let defaults = preflight["defaults"] as? [String: Any],
              defaults["board"] as? String == "muse-s",
              defaults["preset"] as? String == "p61",
              let bluetooth = preflight["bluetooth"] as? [String: Any],
              bluetooth["launcher_context"] as? String == "active",
              let boards = preflight["boards"] as? [[String: Any]] else { return false }
        return boards.contains {
            $0["board"] as? String == "muse-s" &&
            $0["support_category"] as? String == "primary" &&
            $0["static_usable"] as? Bool == true
        }
    }

    func urlSession(
        _ session: URLSession,
        task: URLSessionTask,
        willPerformHTTPRedirection response: HTTPURLResponse,
        newRequest request: URLRequest,
        completionHandler: @escaping (URLRequest?) -> Void
    ) {
        completionHandler(nil)
    }

    private func appendLog(_ text: String) {
        guard !text.isEmpty else { return }
        if isLauncherSelfTest, let payload = ("MUSE_SLEEP_LAB_LAUNCHER_LOG=\(text)\n").data(using: .utf8) {
            FileHandle.standardOutput.write(payload)
        }
        let existing = logView.string
        logView.string = existing.isEmpty ? text : existing + "\n" + text
        logView.scrollToEndOfDocument(nil)
    }

    private func projectRoot() -> String {
        if isBundledDistribution,
           let bundleRoot = Bundle.main.resourceURL?.appendingPathComponent("MuseSleepLab", isDirectory: true) {
            return bundleRoot.path
        }
        if let env = ProcessInfo.processInfo.environment["MUSE_SLEEP_LAB_HOME"], !env.isEmpty {
            return env
        }
        if let resource = Bundle.main.url(forResource: "project_path", withExtension: "txt"),
           let text = try? String(contentsOf: resource, encoding: .utf8) {
            let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
            if !trimmed.isEmpty { return trimmed }
        }
        return FileManager.default.currentDirectoryPath
    }

    private func pythonPath(root: String) -> String {
        if isBundledDistribution {
            return "\(root)/.venv/bin/python3"
        }
        if let configured = ProcessInfo.processInfo.environment["MUSE_SLEEP_LAB_PYTHON"],
           FileManager.default.isExecutableFile(atPath: configured) {
            return configured
        }
        for path in ["\(root)/.venv/bin/python3", "\(root)/.venv/bin/python"] {
            if FileManager.default.isExecutableFile(atPath: path) {
                return path
            }
        }
        for candidate in ["/opt/homebrew/bin/python3", "/usr/local/bin/python3", "/usr/bin/python3"] {
            if FileManager.default.isExecutableFile(atPath: candidate) {
                return candidate
            }
        }
        return "\(root)/.venv/bin/python3"
    }

    private var isBundledDistribution: Bool {
        guard let resource = Bundle.main.url(forResource: "project_path", withExtension: "txt"),
              let text = try? String(contentsOf: resource, encoding: .utf8) else { return false }
        return text.trimmingCharacters(in: .whitespacesAndNewlines) == bundledRootMarker
    }

    private func processEnvironment(bundled: Bool, root: String) -> [String: String] {
        let inherited = ProcessInfo.processInfo.environment
        var environment = bundled ? [:] : inherited
        if bundled {
            for name in ["HOME", "USER", "LOGNAME", "TMPDIR", "LANG", "LC_ALL"] {
                if let value = inherited[name], !value.isEmpty { environment[name] = value }
            }
            for name in ["MUSE_SLEEP_LAB_CACHE_DIR", "MUSE_SLEEP_LAB_LAUNCHER_SELF_TEST", "MUSE_SLEEP_LAB_RECORDINGS_DIR"] {
                if let value = inherited[name], !value.isEmpty { environment[name] = value }
            }
        }
        let systemPath = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
        environment["PATH"] = bundled ? "\(root)/.runtime/bin:\(systemPath)" : systemPath
        environment["MUSE_SLEEP_LAB_LAUNCHED_BY_APP"] = "1"
        let applicationSupport = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("Muse Sleep Lab", isDirectory: true)
        let configuredCache = environment["MUSE_SLEEP_LAB_CACHE_DIR"]?.trimmingCharacters(in: .whitespacesAndNewlines)
        let defaultCacheRoot = FileManager.default.urls(for: .cachesDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("Muse Sleep Lab", isDirectory: true)
        let requestedCacheRoot = configuredCache.flatMap { $0.isEmpty ? nil : URL(fileURLWithPath: $0, isDirectory: true) }
        let bundledRoot = URL(fileURLWithPath: root, isDirectory: true)
            .resolvingSymlinksInPath().standardizedFileURL.path + "/"
        let requestedPath = requestedCacheRoot?.standardizedFileURL.path
        let resolvedRequestedPath = requestedCacheRoot?.resolvingSymlinksInPath().standardizedFileURL.path
        let cachePathIsSymlinked = requestedPath != nil && requestedPath != resolvedRequestedPath
        let cachePathTargetsBundle = resolvedRequestedPath?.hasPrefix(bundledRoot) == true
        let cacheRoot = cachePathIsSymlinked || cachePathTargetsBundle ? defaultCacheRoot : (requestedCacheRoot ?? defaultCacheRoot)
        environment["MUSE_SLEEP_LAB_CACHE_DIR"] = cacheRoot.path
        let cacheDirectories = [
            "MPLCONFIGDIR": cacheRoot.appendingPathComponent("matplotlib", isDirectory: true),
            "NUMBA_CACHE_DIR": cacheRoot.appendingPathComponent("numba", isDirectory: true),
            "PYTHONPYCACHEPREFIX": cacheRoot.appendingPathComponent("python", isDirectory: true),
            "XDG_CACHE_HOME": cacheRoot.appendingPathComponent("xdg", isDirectory: true),
        ]
        for (name, url) in cacheDirectories {
            try? FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
            try? FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: url.path)
            environment[name] = url.path
        }
        if bundled, environment["MUSE_SLEEP_LAB_RECORDINGS_DIR"]?.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty != false {
            environment["MUSE_SLEEP_LAB_RECORDINGS_DIR"] = applicationSupport
                .appendingPathComponent("recordings", isDirectory: true).path
        }
        return environment
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.regular)
app.run()
