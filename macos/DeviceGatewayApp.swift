import ApplicationServices
import Cocoa
import Darwin
import Foundation

// MARK: - Headless POSIX Exec Mode (--exec-wait)

private var gExecChildPid: pid_t = -1

private func forwardExecSignal(_ sig: Int32) {
    let pid = gExecChildPid
    if pid > 0 {
        kill(pid, sig)
    }
}

private func runExecWait(arguments: [String]) -> Int32 {
    guard !arguments.isEmpty else {
        fputs("usage: DeviceGateway --exec-wait <executable> [args...]\n", stderr)
        return 2
    }
    var sa = sigaction()
    sa.__sigaction_u.__sa_handler = forwardExecSignal
    sigemptyset(&sa.sa_mask)
    sa.sa_flags = SA_RESTART
    sigaction(SIGTERM, &sa, nil)
    sigaction(SIGINT, &sa, nil)
    sigaction(SIGHUP, &sa, nil)

    var cArgs: [UnsafeMutablePointer<CChar>?] = arguments.map { strdup($0) }
    cArgs.append(nil)
    defer {
        for ptr in cArgs where ptr != nil {
            free(ptr)
        }
    }

    var child: pid_t = -1
    let rc = arguments[0].withCString { exePtr in
        cArgs.withUnsafeMutableBufferPointer { buf in
            posix_spawn(&child, exePtr, nil, nil, buf.baseAddress, environ)
        }
    }
    if rc != 0 {
        errno = rc
        perror("posix_spawn")
        return 127
    }
    gExecChildPid = child

    var status: Int32 = 0
    while waitpid(child, &status, 0) < 0 {
        if errno != EINTR {
            return 1
        }
    }
    let sig = status & 0x7f
    if sig == 0 {
        return (status >> 8) & 0xff
    }
    return 128 + sig
}

// MARK: - Paths, JSONC & App State

private let kAppLabel = "io.local.devicegateway"

private func expandedPath(_ raw: String) -> String {
    (raw as NSString).expandingTildeInPath
}

private func dgHomeDir() -> URL {
    if let env = ProcessInfo.processInfo.environment["DG_HOME"], !env.isEmpty {
        return URL(fileURLWithPath: expandedPath(env), isDirectory: true)
    }
    return FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".device-gateway", isDirectory: true)
}

private func stripJsoncCommentsAndTrailingCommas(_ raw: String) -> Data {
    enum State {
        case normal, inString, escaped, lineComment, blockComment
    }
    let chars = Array(raw)
    var out: [Character] = []
    out.reserveCapacity(chars.count)
    var i = 0
    var state: State = .normal
    while i < chars.count {
        let ch = chars[i]
        let next: Character? = (i + 1 < chars.count) ? chars[i + 1] : nil
        switch state {
        case .normal:
            if ch == "\"" {
                state = .inString
                out.append(ch)
            } else if ch == "/" && next == "/" {
                state = .lineComment
                i += 1
            } else if ch == "/" && next == "*" {
                state = .blockComment
                i += 1
            } else {
                out.append(ch)
            }
        case .inString:
            out.append(ch)
            if ch == "\\" {
                state = .escaped
            } else if ch == "\"" {
                state = .normal
            }
        case .escaped:
            out.append(ch)
            state = .inString
        case .lineComment:
            if ch == "\n" || ch == "\r" {
                out.append(ch)
                state = .normal
            }
        case .blockComment:
            if ch == "*" && next == "/" {
                state = .normal
                i += 1
            } else if ch == "\n" {
                out.append(ch)
            }
        }
        i += 1
    }

    // Remove trailing commas outside strings
    var cleaned: [Character] = []
    cleaned.reserveCapacity(out.count)
    var inStr = false
    var esc = false
    i = 0
    while i < out.count {
        let ch = out[i]
        if inStr {
            cleaned.append(ch)
            if esc {
                esc = false
            } else if ch == "\\" {
                esc = true
            } else if ch == "\"" {
                inStr = false
            }
            i += 1
            continue
        }
        if ch == "\"" {
            inStr = true
            cleaned.append(ch)
            i += 1
            continue
        }
        if ch == "," {
            var j = i + 1
            while j < out.count && (out[j] == " " || out[j] == "\t" || out[j] == "\n" || out[j] == "\r") {
                j += 1
            }
            if j < out.count && (out[j] == "}" || out[j] == "]") {
                i += 1
                continue
            }
        }
        cleaned.append(ch)
        i += 1
    }
    return String(cleaned).data(using: .utf8) ?? Data()
}

private struct GatewayConfigSummary {
    var host: String = "127.0.0.1"
    var port: Int = 7788
    var publicBaseUrl: String = ""
    var pathSecret: String = "dev"

    var resolvedBaseUrl: String {
        publicBaseUrl.isEmpty ? "http://\(host):\(port)" : publicBaseUrl
    }

    var mcpUrl: String {
        "\(resolvedBaseUrl)/\(pathSecret)/mcp"
    }

    var auditUrl: String {
        "http://\(host):\(port)/\(pathSecret)/audit"
    }

    var localStatusUrl: URL? {
        URL(string: "http://\(host):\(port)/\(pathSecret)/status")
    }

    var localHealthUrl: URL? {
        URL(string: "http://\(host):\(port)/healthz")
    }
}

private func loadGatewayConfigSummary(portOverride: Int?) -> GatewayConfigSummary {
    var summary = GatewayConfigSummary()
    let cfgPath = ProcessInfo.processInfo.environment["DG_CONFIG"]
        .map { URL(fileURLWithPath: expandedPath($0)) }
        ?? dgHomeDir().appendingPathComponent("config.jsonc")
    if let raw = try? String(contentsOf: cfgPath, encoding: .utf8) {
        let data = stripJsoncCommentsAndTrailingCommas(raw)
        if let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] {
            if let h = obj["host"] as? String, !h.isEmpty { summary.host = h }
            if let p = obj["port"] as? Int, p > 0 && p <= 65535 { summary.port = p }
            if let pub = obj["publicBaseUrl"] as? String { summary.publicBaseUrl = pub }
            if let sec = obj["pathSecret"] as? String, !sec.isEmpty { summary.pathSecret = sec }
        }
    }
    if let ov = portOverride, ov > 0 && ov <= 65535 {
        summary.port = ov
    }
    return summary
}

private enum RuntimePreference: String, Codable {
    case auto
    case dev
    case bundled
}

private struct AppState: Codable {
    var mode: RuntimePreference = .auto
    var devRepoPath: String?
}

private func loadAppState() -> AppState {
    let url = dgHomeDir().appendingPathComponent("app-state.json")
    guard let data = try? Data(contentsOf: url),
          let decoded = try? JSONDecoder().decode(AppState.self, from: data) else {
        return AppState()
    }
    return decoded
}

private func saveAppState(_ state: AppState) {
    let home = dgHomeDir()
    try? FileManager.default.createDirectory(at: home, withIntermediateDirectories: true)
    let url = home.appendingPathComponent("app-state.json")
    let encoder = JSONEncoder()
    encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
    if let data = try? encoder.encode(state) {
        try? data.write(to: url, options: .atomic)
    }
}

private func buildEnrichedPath(extraBin: String? = nil) -> String {
    let fm = FileManager.default
    let home = fm.homeDirectoryForCurrentUser.path
    var candidates: [String] = []
    if let extraBin, !extraBin.isEmpty {
        candidates.append(extraBin)
    }
    candidates.append(contentsOf: [
        "\(home)/.local/bin",
        "\(home)/.local/share/lcu/current/bin",
        "/opt/homebrew/bin",
        "/opt/homebrew/sbin",
        "/usr/local/bin",
        "\(home)/.opencode/bin",
        "\(home)/.bun/bin",
        "\(home)/.cargo/bin",
        "\(home)/.orbstack/bin",
    ])
    let nvmBase = "\(home)/.nvm/versions/node"
    if let dirs = try? fm.contentsOfDirectory(atPath: nvmBase) {
        for v in dirs.sorted(by: >) {
            candidates.append("\(nvmBase)/\(v)/bin")
        }
    }
    if let cur = ProcessInfo.processInfo.environment["PATH"] {
        candidates.append(contentsOf: cur.split(separator: ":").map(String.init))
    }
    candidates.append(contentsOf: ["/usr/bin", "/bin", "/usr/sbin", "/sbin"])

    var seen = Set<String>()
    var out: [String] = []
    for dir in candidates where !dir.isEmpty && !seen.contains(dir) {
        seen.insert(dir)
        var isDir: ObjCBool = false
        if fm.fileExists(atPath: dir, isDirectory: &isDir), isDir.boolValue {
            out.append(dir)
        }
    }
    return out.joined(separator: ":")
}

private func findExecutable(_ name: String, inPath pathString: String) -> String? {
    let fm = FileManager.default
    for dir in pathString.split(separator: ":") {
        let full = "\(dir)/\(name)"
        if fm.isExecutableFile(atPath: full) {
            return full
        }
    }
    return nil
}

private func runQuickCommand(
    _ exe: String,
    args: [String],
    env: [String: String]? = nil,
    mergeStderr: Bool = true
) -> (Int32, String) {
    let proc = Process()
    proc.executableURL = URL(fileURLWithPath: exe)
    proc.arguments = args
    if let env { proc.environment = env }
    let pipe = Pipe()
    proc.standardOutput = pipe
    proc.standardError = mergeStderr ? pipe : FileHandle.nullDevice
    do {
        try proc.run()
    } catch {
        return (127, "")
    }
    let data = pipe.fileHandleForReading.readDataToEndOfFile()
    proc.waitUntilExit()
    let text = String(data: data, encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
    return (proc.terminationStatus, text)
}

// MARK: - Unified Adaptive Dots & Vibrant Menu Rows

private enum SemanticColors {
    static func adaptive(light: NSColor, dark: NSColor) -> NSColor {
        NSColor(name: nil) { appearance in
            let match = appearance.bestMatch(from: [.darkAqua, .aqua])
            return (match == .darkAqua) ? dark : light
        }
    }

    static let green = adaptive(
        light: NSColor(calibratedRed: 0.059, green: 0.522, blue: 0.259, alpha: 1.0), // #0F8542
        dark: NSColor(calibratedRed: 0.204, green: 0.827, blue: 0.478, alpha: 1.0)   // #34D37A
    )
    static let amber = adaptive(
        light: NSColor(calibratedRed: 0.722, green: 0.420, blue: 0.020, alpha: 1.0), // #B86B05
        dark: NSColor(calibratedRed: 0.980, green: 0.733, blue: 0.180, alpha: 1.0)   // #FABB2E
    )
    static let red = adaptive(
        light: NSColor(calibratedRed: 0.820, green: 0.161, blue: 0.161, alpha: 1.0), // #D12929
        dark: NSColor(calibratedRed: 0.973, green: 0.420, blue: 0.420, alpha: 1.0)   // #F86B6B
    )
}

private enum DotState {
    case ok, warn, bad, none

    var color: NSColor? {
        switch self {
        case .ok: return SemanticColors.green
        case .warn: return SemanticColors.amber
        case .bad: return SemanticColors.red
        case .none: return nil
        }
    }
}

private final class VibrantMenuView: NSView {
    override var allowsVibrancy: Bool { true }
}

private final class StatusDotView: NSView {
    private let dotColor: NSColor

    init(color: NSColor, frame: NSRect) {
        self.dotColor = color
        super.init(frame: frame)
    }

    @available(*, unavailable)
    required init?(coder: NSCoder) {
        fatalError("init(coder:) has not been implemented")
    }

    override func draw(_ dirtyRect: NSRect) {
        dotColor.setFill()
        NSBezierPath(ovalIn: bounds).fill()
    }
}

private let kMenuContentWidth: CGFloat = 336.0
private let kHorizontalPad: CGFloat = 16.0

private func checkAutomationPermission(bundleId: String, prompt: Bool) -> OSStatus {
    guard let data = bundleId.data(using: .utf8) else { return -1 }
    var targetDesc = AEDesc()
    let err = data.withUnsafeBytes { rawBuf -> OSErr in
        guard let base = rawBuf.baseAddress else { return -1 }
        return AECreateDesc(OSType(typeApplicationBundleID), base, data.count, &targetDesc)
    }
    guard err == noErr else { return OSStatus(err) }
    defer { AEDisposeDesc(&targetDesc) }
    return AEDeterminePermissionToAutomateTarget(&targetDesc, typeWildCard, typeWildCard, prompt)
}

// MARK: - App Delegate & Menu Bar Controller

@main
final class DeviceGatewayApp: NSObject, NSApplicationDelegate, NSMenuDelegate {
    private static var dgBinOverride: String?
    private static var portOverride: Int?

    static func main() {
        let args = Array(CommandLine.arguments.dropFirst())
        if let first = args.first, first == "--exec-wait" {
            let code = runExecWait(arguments: Array(args.dropFirst()))
            Darwin.exit(code)
        }
        if args.count >= 2, args[0] == "--render-preview" {
            _ = NSApplication.shared
            let app = DeviceGatewayApp()
            app.renderPreviewImages(toDir: args[1])
            Darwin.exit(0)
        }
        var i = 0
        while i < args.count {
            if args[i] == "--dg-bin", i + 1 < args.count {
                dgBinOverride = args[i + 1]
                i += 2
                continue
            }
            if args[i] == "--port", i + 1 < args.count, let p = Int(args[i + 1]) {
                portOverride = p
                i += 2
                continue
            }
            i += 1
        }

        let app = NSApplication.shared
        let delegate = DeviceGatewayApp()
        app.delegate = delegate
        app.setActivationPolicy(.accessory)
        app.run()
    }

    private var statusItem: NSStatusItem!
    private let menu = NSMenu()

    private var appState = loadAppState()
    private var childProcess: Process?
    private var managedActiveSourceLabel = "初始化中"
    private var lastBootstrapError: String?
    private var isBootstrapping = false
    private var userStopped = false
    private var shuttingDown = false
    private var externalRunning = false

    // Polled gateway telemetry
    private var liveConnected = false
    private var liveUptimeSeconds = 0
    private var liveJobsRunning = 0
    private var liveJobsQueued = 0
    private var liveGuiStatus = "未连接"
    private var liveGuiTools = 0

    // Probed host environment
    private var envUvValue = "检测中..."
    private var envUvState: DotState = .none
    private var envLcuValue = "检测中..."
    private var envLcuState: DotState = .none
    private var envTunnelValue = "检测中..."
    private var envTunnelState: DotState = .none
    private var envToolsValue = "检测中..."
    private var envToolsState: DotState = .none
    private var envAgentsValue = "检测中..."
    private var envAgentsState: DotState = .none

    // Probed TCC & LCU permissions
    private var permLcuRuntimeValue = "检测中..."
    private var permLcuRuntimeState: DotState = .none
    private var permLcuTccValue = "检测中..."
    private var permLcuTccState: DotState = .none
    private var permAutoValue = "检测中..."
    private var permAutoState: DotState = .none
    private var lcuExecutable: String?
    private var lcuVersion: String?
    private var lcuAppPath: String?

    private var pollTimer: Timer?
    private var sigTermSource: DispatchSourceSignal?
    private var sigIntSource: DispatchSourceSignal?
    private let workerQueue = DispatchQueue(label: "io.local.devicegateway.worker", qos: .utility)

    func applicationDidFinishLaunching(_ notification: Notification) {
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        menu.delegate = self
        menu.showsStateColumn = false
        statusItem.menu = menu
        setupSignalHandlers()
        updateStatusIcon()
        rebuildMenu()

        probeHostEnvironment()
        startOrBootstrapGateway()

        pollTimer = Timer.scheduledTimer(withTimeInterval: 3.0, repeats: true) { [weak self] _ in
            self?.refreshLiveTelemetry()
        }
    }

    func menuWillOpen(_ menu: NSMenu) {
        probeHostEnvironment()
        refreshLiveTelemetry()
    }

    func applicationWillTerminate(_ notification: Notification) {
        shuttingDown = true
        pollTimer?.invalidate()
        stopChildProcessSynchronously()
    }

    private func setupSignalHandlers() {
        signal(SIGTERM, SIG_IGN)
        signal(SIGINT, SIG_IGN)

        let termSrc = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
        termSrc.setEventHandler { [weak self] in
            self?.shuttingDown = true
            NSApp.terminate(nil)
        }
        termSrc.resume()
        sigTermSource = termSrc

        let intSrc = DispatchSource.makeSignalSource(signal: SIGINT, queue: .main)
        intSrc.setEventHandler { [weak self] in
            self?.shuttingDown = true
            NSApp.terminate(nil)
        }
        intSrc.resume()
        sigIntSource = intSrc
    }

    // MARK: - Runtime Source Resolution (Dev Repo vs Bundled Runtime)

    private func bundledGatewayResourceURL() -> URL? {
        guard let res = Bundle.main.resourceURL?.appendingPathComponent("gateway", isDirectory: true),
              FileManager.default.fileExists(atPath: res.appendingPathComponent("pyproject.toml").path) else {
            return nil
        }
        return res
    }

    private func resolvedDevRepoURL() -> URL? {
        let fm = FileManager.default
        var candidates: [String] = []
        if let saved = appState.devRepoPath, !saved.isEmpty {
            candidates.append(expandedPath(saved))
        }
        if let hintPath = Bundle.main.path(forResource: "dev-repo-hint", ofType: "txt"),
           let hint = try? String(contentsOfFile: hintPath, encoding: .utf8) {
            let trimmed = hint.trimmingCharacters(in: .whitespacesAndNewlines)
            if !trimmed.isEmpty { candidates.append(trimmed) }
        }
        for path in candidates {
            let repo = URL(fileURLWithPath: path, isDirectory: true)
            let pyproject = repo.appendingPathComponent("pyproject.toml").path
            let dgBin = repo.appendingPathComponent(".venv/bin/dg").path
            if fm.fileExists(atPath: pyproject), fm.isExecutableFile(atPath: dgBin) {
                return repo
            }
        }
        return nil
    }

    private func activeModeIsDev() -> Bool {
        if Self.dgBinOverride != nil { return true }
        switch appState.mode {
        case .dev:
            return resolvedDevRepoURL() != nil
        case .bundled:
            return false
        case .auto:
            return resolvedDevRepoURL() != nil
        }
    }

    // MARK: - Bootstrap & Child Process Supervision

    private func startOrBootstrapGateway() {
        guard !isBootstrapping else { return }
        userStopped = false
        lastBootstrapError = nil

        if let explicitDg = Self.dgBinOverride, FileManager.default.isExecutableFile(atPath: explicitDg) {
            let workDir = resolvedDevRepoURL() ?? dgHomeDir()
            managedActiveSourceLabel = "指定入口 (\(URL(fileURLWithPath: explicitDg).deletingLastPathComponent().path))"
            launchGatewayIfNeeded(dgBin: explicitDg, workDir: workDir)
            return
        }

        if appState.mode == .dev && resolvedDevRepoURL() == nil {
            lastBootstrapError = "未找到开发仓库 .venv/bin/dg，请重新选择目录或切回内置包模式"
            managedActiveSourceLabel = "开发模式不可用"
            updateStatusIcon()
            rebuildMenu()
            return
        }

        if activeModeIsDev(), let repo = resolvedDevRepoURL() {
            let dgBin = repo.appendingPathComponent(".venv/bin/dg").path
            managedActiveSourceLabel = "开发目录 (\(repo.lastPathComponent)/.venv)"
            launchGatewayIfNeeded(dgBin: dgBin, workDir: repo)
            return
        }

        guard let bundledSrc = bundledGatewayResourceURL() else {
            lastBootstrapError = "App 包内缺少 gateway 源码资源"
            updateStatusIcon()
            rebuildMenu()
            return
        }

        isBootstrapping = true
        managedActiveSourceLabel = "内置包 (~/.device-gateway/runtime)"
        updateStatusIcon()
        rebuildMenu()

        workerQueue.async { [weak self] in
            guard let self else { return }
            let result = self.prepareBundledRuntime(from: bundledSrc)
            DispatchQueue.main.async {
                self.isBootstrapping = false
                switch result {
                case .success(let info):
                    if let pw = info.initialPassword {
                        self.presentInitialPasswordAlert(password: pw)
                    }
                    self.launchGatewayIfNeeded(dgBin: info.dgBin, workDir: info.workDir)
                case .failure(let err):
                    self.lastBootstrapError = err.localizedDescription
                    self.updateStatusIcon()
                    self.rebuildMenu()
                }
            }
        }
    }

    private struct BundledPrepResult {
        let dgBin: String
        let workDir: URL
        let initialPassword: String?
    }

    private enum PrepError: LocalizedError {
        case message(String)
        var errorDescription: String? {
            switch self { case .message(let m): return m }
        }
    }

    private func prepareBundledRuntime(from bundledSrc: URL) -> Result<BundledPrepResult, PrepError> {
        let fm = FileManager.default
        let pathStr = buildEnrichedPath()
        guard let uvBin = findExecutable("uv", inPath: pathStr) else {
            return .failure(.message("缺少系统 uv，请先在终端执行 brew install uv"))
        }

        let runtimeRoot = dgHomeDir().appendingPathComponent("runtime", isDirectory: true)
        let runtimeGateway = runtimeRoot.appendingPathComponent("gateway", isDirectory: true)
        let runtimeVenv = runtimeRoot.appendingPathComponent(".venv", isDirectory: true)
        let runtimeDg = runtimeVenv.appendingPathComponent("bin/dg").path
        let srcStampFile = bundledSrc.appendingPathComponent(".bundle-stamp")
        let dstStampFile = runtimeGateway.appendingPathComponent(".bundle-stamp")

        let srcStamp = (try? String(contentsOf: srcStampFile, encoding: .utf8))?.trimmingCharacters(in: .whitespacesAndNewlines) ?? "dev"
        let dstStamp = (try? String(contentsOf: dstStampFile, encoding: .utf8))?.trimmingCharacters(in: .whitespacesAndNewlines)

        if srcStamp != dstStamp || !fm.isExecutableFile(atPath: runtimeDg) {
            do {
                try fm.createDirectory(at: runtimeRoot, withIntermediateDirectories: true)
                if fm.fileExists(atPath: runtimeGateway.path) {
                    try fm.removeItem(at: runtimeGateway)
                }
                try fm.copyItem(at: bundledSrc, to: runtimeGateway)
            } catch {
                return .failure(.message("复制内置源码失败: \(error.localizedDescription)"))
            }

            var env = ProcessInfo.processInfo.environment
            env["PATH"] = pathStr
            env["UV_PROJECT_ENVIRONMENT"] = runtimeVenv.path
            let (rc, output) = runQuickCommand(
                uvBin,
                args: ["sync", "--frozen", "--no-dev", "--directory", runtimeGateway.path],
                env: env
            )
            if rc != 0 || !fm.isExecutableFile(atPath: runtimeDg) {
                let tail = output.split(separator: "\n").suffix(4).joined(separator: " | ")
                return .failure(.message("uv sync 失败 (exit \(rc)): \(tail)"))
            }
        }

        // First-run dg init if config.jsonc or auth.json is missing
        var initialPw: String?
        let cfgExists = fm.fileExists(atPath: dgHomeDir().appendingPathComponent("config.jsonc").path)
        let authExists = fm.fileExists(atPath: dgHomeDir().appendingPathComponent("auth.json").path)
        if !cfgExists || !authExists {
            var env = ProcessInfo.processInfo.environment
            env["DG_HOME"] = dgHomeDir().path
            env["PATH"] = buildEnrichedPath(extraBin: runtimeVenv.appendingPathComponent("bin").path)
            let (rc, initOut) = runQuickCommand(runtimeDg, args: ["init"], env: env)
            if rc != 0 {
                return .failure(.message("dg init 失败: \(initOut)"))
            }
            for line in initOut.components(separatedBy: .newlines) {
                if let r = line.range(of: "Owner password:") {
                    let rest = line[r.upperBound...].trimmingCharacters(in: .whitespaces)
                    if let token = rest.split(separator: " ").first {
                        initialPw = String(token)
                    }
                }
            }
        }

        return .success(BundledPrepResult(dgBin: runtimeDg, workDir: runtimeGateway, initialPassword: initialPw))
    }

    private func launchGatewayIfNeeded(dgBin: String, workDir: URL) {
        if let proc = childProcess, proc.isRunning {
            updateStatusIcon()
            rebuildMenu()
            return
        }

        // Check if an external dg serve is already listening on configured port before spawning
        let cfg = loadGatewayConfigSummary(portOverride: Self.portOverride)
        checkPortAlive(healthUrl: cfg.localHealthUrl) { [weak self] alive in
            guard let self else { return }
            if alive {
                self.externalRunning = true
                self.liveConnected = true
                self.lastBootstrapError = nil
                self.refreshLiveTelemetry()
                return
            }
            self.externalRunning = false
            self.spawnChildDgServe(dgBin: dgBin, workDir: workDir)
        }
    }

    private func spawnChildDgServe(dgBin: String, workDir: URL) {
        let fm = FileManager.default
        let home = dgHomeDir()
        let logsDir = home.appendingPathComponent("logs", isDirectory: true)
        try? fm.createDirectory(at: logsDir, withIntermediateDirectories: true)

        let outLog = logsDir.appendingPathComponent("dg-server.out.log")
        let errLog = logsDir.appendingPathComponent("dg-server.err.log")
        if !fm.fileExists(atPath: outLog.path) { fm.createFile(atPath: outLog.path, contents: nil) }
        if !fm.fileExists(atPath: errLog.path) { fm.createFile(atPath: errLog.path, contents: nil) }

        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: dgBin)
        var serveArgs = ["serve"]
        if let port = Self.portOverride {
            serveArgs.append(contentsOf: ["--port", String(port)])
        }
        proc.arguments = serveArgs
        proc.currentDirectoryURL = workDir

        var env = ProcessInfo.processInfo.environment
        env["DG_HOME"] = home.path
        let dgDir = URL(fileURLWithPath: dgBin).deletingLastPathComponent().path
        env["PATH"] = buildEnrichedPath(extraBin: dgDir)
        proc.environment = env

        if let outFh = try? FileHandle(forWritingTo: outLog) {
            outFh.seekToEndOfFile()
            proc.standardOutput = outFh
        }
        if let errFh = try? FileHandle(forWritingTo: errLog) {
            errFh.seekToEndOfFile()
            proc.standardError = errFh
        }

        proc.terminationHandler = { [weak self] terminated in
            DispatchQueue.main.async {
                guard let self else { return }
                if self.childProcess === terminated {
                    self.childProcess = nil
                }
                self.liveConnected = false
                if !self.shuttingDown && !self.userStopped && terminated.terminationStatus != 0 {
                    self.lastBootstrapError = "dg serve 退出 (code \(terminated.terminationStatus))"
                }
                self.updateStatusIcon()
                self.rebuildMenu()
            }
        }

        do {
            try proc.run()
            childProcess = proc
            lastBootstrapError = nil
            updateStatusIcon()
            rebuildMenu()
            DispatchQueue.main.asyncAfter(deadline: .now() + 1.2) { [weak self] in
                self?.refreshLiveTelemetry()
            }
        } catch {
            lastBootstrapError = "启动 dg serve 失败: \(error.localizedDescription)"
            updateStatusIcon()
            rebuildMenu()
        }
    }

    private func stopChildProcessSynchronously() {
        userStopped = true
        guard let proc = childProcess, proc.isRunning else {
            childProcess = nil
            return
        }
        proc.terminate()
        let deadline = Date().addingTimeInterval(3.0)
        while proc.isRunning && Date() < deadline {
            Thread.sleep(forTimeInterval: 0.05)
        }
        childProcess = nil
        liveConnected = false
        updateStatusIcon()
        rebuildMenu()
    }

    // MARK: - Telemetry & Host Environment Probe

    private func checkPortAlive(healthUrl: URL?, completion: @escaping (Bool) -> Void) {
        guard let url = healthUrl else {
            completion(false)
            return
        }
        var req = URLRequest(url: url, timeoutInterval: 0.6)
        req.httpMethod = "GET"
        URLSession.shared.dataTask(with: req) { _, resp, _ in
            let ok = (resp as? HTTPURLResponse)?.statusCode == 200
            DispatchQueue.main.async { completion(ok) }
        }.resume()
    }

    private func refreshLiveTelemetry() {
        let cfg = loadGatewayConfigSummary(portOverride: Self.portOverride)
        guard let url = cfg.localStatusUrl else { return }
        var req = URLRequest(url: url, timeoutInterval: 1.5)
        req.httpMethod = "GET"
        URLSession.shared.dataTask(with: req) { [weak self] data, resp, _ in
            guard let self else { return }
            let okHttp = (resp as? HTTPURLResponse)?.statusCode == 200
            var parsed: [String: Any]?
            if okHttp, let data {
                parsed = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
            }
            DispatchQueue.main.async {
                if let info = parsed, (info["ok"] as? Bool) == true {
                    self.liveConnected = true
                    self.externalRunning = (self.childProcess == nil)
                    self.liveUptimeSeconds = (info["gatewayUptimeSeconds"] as? Int)
                        ?? (info["uptimeSeconds"] as? Int ?? 0)
                    if let jobs = info["jobs"] as? [String: Any] {
                        self.liveJobsRunning = jobs["running"] as? Int ?? 0
                        self.liveJobsQueued = jobs["queued"] as? Int ?? 0
                    }
                    if let mounts = info["mounts"] as? [[String: Any]],
                       let gui = mounts.first(where: { ($0["name"] as? String) == "gui" }) {
                        self.liveGuiStatus = gui["status"] as? String ?? "unknown"
                        self.liveGuiTools = (gui["totalToolCount"] as? Int)
                            ?? (gui["toolCount"] as? Int ?? 0)
                    } else {
                        self.liveGuiStatus = "未挂载"
                        self.liveGuiTools = 0
                    }
                } else {
                    self.liveConnected = false
                    self.externalRunning = false
                }
                self.updateStatusIcon()
                self.rebuildMenu()
            }
        }.resume()
    }

    private func findLcuExecutable(inPath pathStr: String) -> String? {
        let fm = FileManager.default
        let home = fm.homeDirectoryForCurrentUser.path
        for candidate in [
            "\(home)/.local/bin/lcu",
            "\(home)/.local/share/lcu/current/bin/lcu",
        ] where fm.isExecutableFile(atPath: candidate) {
            return candidate
        }
        return findExecutable("lcu", inPath: pathStr)
    }

    private func probeHostEnvironment() {
        let guiStatusSnapshot = liveGuiStatus
        let guiToolsSnapshot = liveGuiTools
        workerQueue.async { [weak self] in
            guard let self else { return }
            let pathStr = buildEnrichedPath()

            // 1. uv
            let uvVal: String
            let uvSt: DotState
            if let uv = findExecutable("uv", inPath: pathStr) {
                let (_, ver) = runQuickCommand(uv, args: ["--version"])
                let shortVer = ver.replacingOccurrences(of: "uv ", with: "").split(separator: " ").first.map(String.init) ?? "已安装"
                uvVal = shortVer
                uvSt = .ok
            } else {
                uvVal = "未安装"
                uvSt = .warn
            }

            // 2. LCU & ChatGPT.app GUI Runtime
            let lcuExe = self.findLcuExecutable(inPath: pathStr)
            let lcuVal: String
            let lcuSt: DotState
            var lcuVer: String?
            var detectedAppPath: String?
            var runtimeVal = "未安装"
            var runtimeSt: DotState = .warn
            var tccVal = "需安装 LCU"
            var tccSt: DotState = .warn

            if let lcuExe {
                let (stRc, stOut) = runQuickCommand(lcuExe, args: ["status", "--json"], mergeStderr: false)
                var hasChatGptApp = false
                var appVer: String?
                if stRc == 0,
                   let data = stOut.data(using: .utf8),
                   let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] {
                    lcuVer = obj["lcu_version"] as? String
                    if let app = obj["app"] as? [String: Any] {
                        appVer = app["version"] as? String
                        if let appPath = app["path"] as? String, !appPath.isEmpty {
                            detectedAppPath = appPath
                            hasChatGptApp = FileManager.default.fileExists(atPath: appPath)
                        }
                    }
                }

                let verSuffix = lcuVer.map { " · v\($0)" } ?? ""
                if guiStatusSnapshot == "connected" {
                    lcuVal = "已连接 · \(guiToolsSnapshot) tools\(verSuffix)"
                    lcuSt = .ok
                } else if !hasChatGptApp {
                    lcuVal = "缺 ChatGPT.app\(verSuffix)"
                    lcuSt = .warn
                } else {
                    lcuVal = "已安装\(verSuffix) · \(guiStatusSnapshot)"
                    lcuSt = .warn
                }

                if hasChatGptApp {
                    if let appVer, !appVer.isEmpty {
                        runtimeVal = "ChatGPT \(appVer)"
                    } else {
                        runtimeVal = "ChatGPT 已就绪"
                    }
                    runtimeSt = .ok
                    tccVal = "由 ChatGPT/LCU 管理"
                    tccSt = .none
                } else {
                    runtimeVal = "缺少 ChatGPT.app"
                    runtimeSt = .warn
                    tccVal = "缺少 ChatGPT.app"
                    tccSt = .warn
                }
            } else {
                lcuVal = "未安装"
                lcuSt = .warn
            }

            // 3. DeviceGateway AppleScript Automation permission (probe always-running Finder)
            let aeFinder = checkAutomationPermission(bundleId: "com.apple.finder", prompt: false)
            let safariRunning = NSWorkspace.shared.runningApplications.contains {
                $0.bundleIdentifier == "com.apple.Safari"
            }
            let aeSafari: OSStatus = safariRunning
                ? checkAutomationPermission(bundleId: "com.apple.Safari", prompt: false)
                : noErr
            let autoVal: String
            let autoSt: DotState
            if aeFinder == OSStatus(-1743) || aeSafari == OSStatus(-1743) { // errAEEventNotPermitted
                autoVal = (aeFinder == noErr) ? "部分已拒" : "已拒绝"
                autoSt = .bad
            } else if aeFinder == noErr {
                autoVal = "已授权"
                autoSt = .ok
            } else if aeFinder == OSStatus(-1744) { // errAEEventWouldRequireUserConsent
                autoVal = "待授权"
                autoSt = .warn
            } else {
                autoVal = "按需触发"
                autoSt = .none
            }

            // 4. cloudflared
            let cfBin = findExecutable("cloudflared", inPath: pathStr)
            let (pgRc, _) = runQuickCommand("/usr/bin/pgrep", args: ["-x", "cloudflared"])
            let tunnelVal: String
            let tunnelSt: DotState
            if pgRc == 0 {
                tunnelVal = "运行中"
                tunnelSt = .ok
            } else if cfBin != nil {
                tunnelVal = "未运行"
                tunnelSt = .warn
            } else {
                tunnelVal = "未安装"
                tunnelSt = .none
            }

            // 5. rg & trash
            let rgOk = findExecutable("rg", inPath: pathStr) != nil
            let trashOk = findExecutable("trash", inPath: pathStr) != nil
            let toolsVal = (rgOk && trashOk)
                ? "rg · trash"
                : "rg \(rgOk ? "✓" : "×") · trash \(trashOk ? "✓" : "×")"
            let toolsSt: DotState = (rgOk && trashOk) ? .ok : .warn

            // 6. Agent CLIs
            let agents = ["opencode", "claude", "codex"].filter { findExecutable($0, inPath: pathStr) != nil }
            let agentsVal = agents.isEmpty ? "无" : agents.joined(separator: " · ")
            let agentsSt: DotState = agents.isEmpty ? .none : .ok

            DispatchQueue.main.async {
                self.lcuExecutable = lcuExe
                self.lcuVersion = lcuVer
                self.lcuAppPath = detectedAppPath
                self.envUvValue = uvVal
                self.envUvState = uvSt
                self.envLcuValue = lcuVal
                self.envLcuState = lcuSt
                self.envTunnelValue = tunnelVal
                self.envTunnelState = tunnelSt
                self.envToolsValue = toolsVal
                self.envToolsState = toolsSt
                self.envAgentsValue = agentsVal
                self.envAgentsState = agentsSt
                self.permLcuRuntimeValue = runtimeVal
                self.permLcuRuntimeState = runtimeSt
                self.permLcuTccValue = tccVal
                self.permLcuTccState = tccSt
                self.permAutoValue = autoVal
                self.permAutoState = autoSt
                self.rebuildMenu()
            }
        }
    }

    // MARK: - Menu Bar UI & Actions

    private func updateStatusIcon() {
        guard let btn = statusItem.button else { return }
        let symName: String
        let badgeText: String?

        if isBootstrapping {
            symName = "arrow.triangle.2.circlepath"
            badgeText = " 同步中"
        } else if liveConnected {
            symName = "server.rack"
            badgeText = nil
        } else if childProcess?.isRunning == true {
            symName = "server.rack"
            badgeText = " …"
        } else {
            symName = "exclamationmark.triangle"
            badgeText = " 离线"
        }

        if let img = NSImage(systemSymbolName: symName, accessibilityDescription: "DeviceGateway") {
            img.isTemplate = true
            btn.image = img
            if let badgeText {
                btn.attributedTitle = NSAttributedString(
                    string: badgeText,
                    attributes: [
                        .font: NSFont.menuBarFont(ofSize: 12),
                        .foregroundColor: NSColor.labelColor,
                    ]
                )
                btn.imagePosition = .imageLeft
            } else {
                btn.attributedTitle = NSAttributedString()
                btn.title = ""
                btn.imagePosition = .imageOnly
            }
        } else {
            btn.title = liveConnected ? "DG" : "DG · 离线"
        }
        // Avoid macOS 27.2 MenuBarAgent stuck NSStatusItem tooltip bug (FB25538547).
        btn.toolTip = nil
    }

    private func formatUptime(_ seconds: Int) -> String {
        let s = max(0, seconds)
        let days = s / 86400
        let hours = (s % 86400) / 3600
        let mins = (s % 3600) / 60
        if days > 0 {
            return "\(days)天\(hours)小时\(mins)分"
        }
        if hours > 0 {
            return "\(hours)小时\(mins)分"
        }
        if mins > 0 {
            return "\(mins)分"
        }
        return "\(s)秒"
    }

    private func makeLabel(
        _ text: String,
        font: NSFont,
        color: NSColor,
        align: NSTextAlignment = .left
    ) -> NSTextField {
        let field = NSTextField(labelWithString: text)
        field.font = font
        field.textColor = color
        field.alignment = align
        field.isEditable = false
        field.isSelectable = false
        field.drawsBackground = false
        field.isBezeled = false
        field.lineBreakMode = .byTruncatingTail
        return field
    }

    private func buildHeaderView(port: Int) -> NSView {
        let dotState: DotState
        let statusRightText: String
        if isBootstrapping {
            dotState = .warn
            statusRightText = "同步环境中"
        } else if liveConnected {
            dotState = .ok
            let tag = externalRunning ? "外部" : "运行中"
            statusRightText = ":\(port) · \(tag)"
        } else if childProcess?.isRunning == true {
            dotState = .warn
            statusRightText = ":\(port) · 启动中"
        } else {
            dotState = .bad
            statusRightText = "已停止"
        }

        let subtitleLeft = managedActiveSourceLabel
        let subtitleRight: String
        if liveConnected {
            let jobSuffix = (liveJobsRunning > 0 || liveJobsQueued > 0)
                ? "\(liveJobsRunning) 作业 · "
                : ""
            subtitleRight = "\(jobSuffix)已运行 \(formatUptime(liveUptimeSeconds))"
        } else {
            subtitleRight = ""
        }

        let hasErr = (lastBootstrapError != nil)
        let height: CGFloat = hasErr ? 72.0 : 54.0
        let root = VibrantMenuView(frame: NSRect(x: 0, y: 0, width: kMenuContentWidth, height: height))

        let topY: CGFloat = height - 26.0
        let titleLbl = makeLabel(
            "DeviceGateway",
            font: NSFont.systemFont(ofSize: 13.5, weight: .semibold),
            color: .labelColor
        )
        titleLbl.frame = NSRect(x: kHorizontalPad, y: topY, width: 156.0, height: 18.0)
        root.addSubview(titleLbl)

        let dotSize: CGFloat = 6.5
        let dotGap: CGFloat = (dotState.color != nil) ? (dotSize + 6.0) : 0.0
        let statusLbl = makeLabel(
            statusRightText,
            font: NSFont.monospacedDigitSystemFont(ofSize: 12.0, weight: .regular),
            color: .secondaryLabelColor,
            align: .right
        )
        let statusW = max(80.0, kMenuContentWidth - 180.0 - kHorizontalPad - dotGap)
        statusLbl.frame = NSRect(
            x: kMenuContentWidth - kHorizontalPad - dotGap - statusW,
            y: topY + 0.5,
            width: statusW,
            height: 16.0
        )
        root.addSubview(statusLbl)

        if let col = dotState.color {
            let dot = StatusDotView(
                color: col,
                frame: NSRect(
                    x: kMenuContentWidth - kHorizontalPad - dotSize,
                    y: topY + 5.0,
                    width: dotSize,
                    height: dotSize
                )
            )
            root.addSubview(dot)
        }

        let subY: CGFloat = topY - 19.0
        let rightWidth: CGFloat = subtitleRight.isEmpty ? 0.0 : 104.0
        let leftLbl = makeLabel(
            subtitleLeft,
            font: NSFont.systemFont(ofSize: 11.5, weight: .regular),
            color: .secondaryLabelColor
        )
        leftLbl.frame = NSRect(
            x: kHorizontalPad,
            y: subY,
            width: kMenuContentWidth - (kHorizontalPad * 2.0) - rightWidth,
            height: 15.0
        )
        root.addSubview(leftLbl)

        if !subtitleRight.isEmpty {
            let rightLbl = makeLabel(
                subtitleRight,
                font: NSFont.monospacedDigitSystemFont(ofSize: 11.5, weight: .regular),
                color: .secondaryLabelColor,
                align: .right
            )
            rightLbl.frame = NSRect(
                x: kMenuContentWidth - kHorizontalPad - rightWidth,
                y: subY,
                width: rightWidth,
                height: 15.0
            )
            root.addSubview(rightLbl)
        }

        if let err = lastBootstrapError {
            let errLbl = makeLabel(
                err,
                font: NSFont.systemFont(ofSize: 11.5, weight: .medium),
                color: SemanticColors.red
            )
            errLbl.frame = NSRect(
                x: kHorizontalPad,
                y: 5.0,
                width: kMenuContentWidth - (kHorizontalPad * 2.0),
                height: 15.0
            )
            root.addSubview(errLbl)
        }
        return root
    }

    private func buildSectionTitleView(_ title: String) -> NSView {
        let root = VibrantMenuView(frame: NSRect(x: 0, y: 0, width: kMenuContentWidth, height: 22.0))
        let lbl = makeLabel(
            title,
            font: NSFont.systemFont(ofSize: 11.0, weight: .semibold),
            color: .secondaryLabelColor
        )
        lbl.frame = NSRect(
            x: kHorizontalPad,
            y: 4.0,
            width: kMenuContentWidth - (kHorizontalPad * 2.0),
            height: 14.0
        )
        root.addSubview(lbl)
        return root
    }

    private func buildKeyValueRowView(label: String, value: String, state: DotState) -> NSView {
        let height: CGFloat = 22.0
        let root = VibrantMenuView(frame: NSRect(x: 0, y: 0, width: kMenuContentWidth, height: height))

        let leftLbl = makeLabel(
            label,
            font: NSFont.systemFont(ofSize: 12.5, weight: .regular),
            color: .labelColor
        )
        leftLbl.frame = NSRect(x: kHorizontalPad, y: 3.0, width: 132.0, height: 16.0)
        root.addSubview(leftLbl)

        let valLbl = makeLabel(
            value,
            font: NSFont.monospacedDigitSystemFont(ofSize: 12.0, weight: .regular),
            color: .secondaryLabelColor,
            align: .right
        )
        let dotSize: CGFloat = 6.5
        let dotGap: CGFloat = (state.color != nil) ? (dotSize + 6.0) : 0.0
        let valWidth = max(60.0, kMenuContentWidth - 152.0 - kHorizontalPad - dotGap)
        valLbl.frame = NSRect(
            x: kMenuContentWidth - kHorizontalPad - dotGap - valWidth,
            y: 3.5,
            width: valWidth,
            height: 15.5
        )
        root.addSubview(valLbl)

        if let col = state.color {
            let dot = StatusDotView(
                color: col,
                frame: NSRect(
                    x: kMenuContentWidth - kHorizontalPad - dotSize,
                    y: 7.5,
                    width: dotSize,
                    height: dotSize
                )
            )
            root.addSubview(dot)
        }
        return root
    }

    private func wrapMenuItem(_ view: NSView) -> NSMenuItem {
        let item = NSMenuItem()
        item.view = view
        return item
    }

    private func makeActionItem(
        title: String,
        action: Selector?,
        key: String = "",
        enabled: Bool = true
    ) -> NSMenuItem {
        let item = NSMenuItem(title: title, action: action, keyEquivalent: key)
        item.target = self
        item.isEnabled = enabled
        return item
    }

    private func rebuildMenu() {
        menu.removeAllItems()
        let cfg = loadGatewayConfigSummary(portOverride: Self.portOverride)

        // Header
        menu.addItem(wrapMenuItem(buildHeaderView(port: cfg.port)))

        // Source Mode Submenu
        let modeMenu = NSMenu()
        modeMenu.showsStateColumn = true
        let autoItem = NSMenuItem(title: "自动（开发目录优先，否则内置包）", action: #selector(selectModeAuto), keyEquivalent: "")
        autoItem.state = (appState.mode == .auto) ? .on : .off
        autoItem.target = self
        modeMenu.addItem(autoItem)

        let devItem = NSMenuItem(title: "强制本地开发目录 (.venv)", action: #selector(selectModeDev), keyEquivalent: "")
        devItem.state = (appState.mode == .dev) ? .on : .off
        devItem.isEnabled = (resolvedDevRepoURL() != nil)
        devItem.target = self
        modeMenu.addItem(devItem)

        let bundledItem = NSMenuItem(title: "使用内置包 (~/.device-gateway/runtime)", action: #selector(selectModeBundled), keyEquivalent: "")
        bundledItem.state = (appState.mode == .bundled) ? .on : .off
        bundledItem.isEnabled = (bundledGatewayResourceURL() != nil)
        bundledItem.target = self
        modeMenu.addItem(bundledItem)

        modeMenu.addItem(.separator())
        let pickRepoItem = NSMenuItem(title: "选择本地开发仓库目录...", action: #selector(chooseDevRepoFolder), keyEquivalent: "")
        pickRepoItem.target = self
        modeMenu.addItem(pickRepoItem)

        let modeRoot = makeActionItem(title: "运行源模式", action: nil)
        modeRoot.submenu = modeMenu
        menu.addItem(modeRoot)

        menu.addItem(.separator())

        // Lifecycle Controls
        let isManagedRunning = (childProcess?.isRunning == true)
        if !liveConnected && !isManagedRunning && !isBootstrapping {
            menu.addItem(makeActionItem(title: "启动网关", action: #selector(actionStartGateway), key: "s"))
        }
        menu.addItem(
            makeActionItem(
                title: "重启网关",
                action: #selector(actionRestartGateway),
                key: "r",
                enabled: !externalRunning && !isBootstrapping
            )
        )
        if isManagedRunning {
            menu.addItem(makeActionItem(title: "停止网关", action: #selector(actionStopGateway)))
        }

        menu.addItem(.separator())

        // Permissions Section (LCU runtime, TCC settings shortcut, AppleScript)
        menu.addItem(wrapMenuItem(buildSectionTitleView("权限状态")))
        menu.addItem(wrapMenuItem(buildKeyValueRowView(label: "LCU 运行时", value: permLcuRuntimeValue, state: permLcuRuntimeState)))
        menu.addItem(wrapMenuItem(buildKeyValueRowView(label: "辅助功能 / 录屏", value: permLcuTccValue, state: permLcuTccState)))
        menu.addItem(wrapMenuItem(buildKeyValueRowView(label: "AppleScript 自动化", value: permAutoValue, state: permAutoState)))

        if permAutoState == .warn || permAutoState == .bad {
            menu.addItem(makeActionItem(title: "请求待授权权限...", action: #selector(actionRequestPermissions)))
        }

        let privacyMenu = NSMenu()
        for (title, sel) in [
            ("辅助功能", #selector(actionOpenPrivacyAccessibility)),
            ("录屏与系统录音", #selector(actionOpenPrivacyScreenCapture)),
            ("自动化", #selector(actionOpenPrivacyAutomation)),
            ("文件和文件夹", #selector(actionOpenPrivacyFiles)),
        ] {
            let pItem = NSMenuItem(title: title, action: sel, keyEquivalent: "")
            pItem.target = self
            privacyMenu.addItem(pItem)
        }
        let privacyRoot = makeActionItem(title: "打开系统隐私设置", action: nil)
        privacyRoot.submenu = privacyMenu
        menu.addItem(privacyRoot)

        menu.addItem(.separator())

        // Host Environment Section (unified two-column layout)
        menu.addItem(wrapMenuItem(buildSectionTitleView("系统环境")))
        menu.addItem(wrapMenuItem(buildKeyValueRowView(label: "uv", value: envUvValue, state: envUvState)))
        let verSuffix = lcuVersion.map { " · v\($0)" } ?? ""
        let lcuVal = (liveGuiStatus == "connected") ? "已连接 · \(liveGuiTools) tools\(verSuffix)" : envLcuValue
        let lcuSt: DotState = (liveGuiStatus == "connected") ? .ok : envLcuState
        menu.addItem(wrapMenuItem(buildKeyValueRowView(label: "LCU (GUI)", value: lcuVal, state: lcuSt)))
        menu.addItem(wrapMenuItem(buildKeyValueRowView(label: "Cloudflare 隧道", value: envTunnelValue, state: envTunnelState)))
        menu.addItem(wrapMenuItem(buildKeyValueRowView(label: "基础工具", value: envToolsValue, state: envToolsState)))
        menu.addItem(wrapMenuItem(buildKeyValueRowView(label: "Agent CLI", value: envAgentsValue, state: envAgentsState)))
        menu.addItem(makeActionItem(title: "刷新状态与权限", action: #selector(actionRefreshProbe)))

        menu.addItem(.separator())

        // Quick Actions
        menu.addItem(makeActionItem(title: "复制 MCP 端点地址", action: #selector(actionCopyMcpUrl), key: "c"))
        menu.addItem(makeActionItem(title: "打开 Web 审计控制台", action: #selector(actionOpenAudit), key: "o"))
        menu.addItem(makeActionItem(title: "重置并复制 Owner 密码...", action: #selector(actionResetPassword)))
        menu.addItem(makeActionItem(title: "打开配置目录 (~/.device-gateway)", action: #selector(actionOpenDgHome)))
        menu.addItem(makeActionItem(title: "查看服务日志", action: #selector(actionOpenLogs)))

        menu.addItem(.separator())

        // Autostart Toggle + Quit
        let autostartTitle = isLaunchAgentInstalled() ? "开机自启：已开启" : "开机自启：未开启"
        menu.addItem(makeActionItem(title: autostartTitle, action: #selector(actionToggleAutostart)))
        menu.addItem(makeActionItem(title: "退出 DeviceGateway", action: #selector(actionQuit), key: "q"))
    }

    private func renderPreviewImages(toDir dirPath: String) {
        liveConnected = true
        managedActiveSourceLabel = "开发目录 (device-gateway/.venv)"
        liveUptimeSeconds = 185
        liveJobsRunning = 0
        liveJobsQueued = 0
        permLcuRuntimeValue = "ChatGPT 26.1204.51411"; permLcuRuntimeState = .ok
        permLcuTccValue = "由 ChatGPT/LCU 管理"; permLcuTccState = .none
        permAutoValue = "待授权"; permAutoState = .warn
        envUvValue = "0.13.10"; envUvState = .ok
        envLcuValue = "已连接 · 2 tools · v0.16.0"; envLcuState = .ok
        envTunnelValue = "运行中"; envTunnelState = .ok
        envToolsValue = "rg · trash"; envToolsState = .ok
        envAgentsValue = "opencode · codex"; envAgentsState = .ok

        let outDir = URL(fileURLWithPath: dirPath, isDirectory: true)
        try? FileManager.default.createDirectory(at: outDir, withIntermediateDirectories: true)

        let specs: [(String, NSAppearance.Name, NSColor)] = [
            ("preview-midgray.png", .aqua, NSColor(calibratedRed: 0.54, green: 0.54, blue: 0.56, alpha: 1.0)),
            ("preview-light.png", .aqua, NSColor(calibratedRed: 0.925, green: 0.925, blue: 0.933, alpha: 1.0)),
            ("preview-dark.png", .darkAqua, NSColor(calibratedRed: 0.141, green: 0.145, blue: 0.157, alpha: 1.0)),
        ]

        for (filename, appName, bgColor) in specs {
            let views: [NSView] = [
                buildHeaderView(port: 7788),
                buildSectionTitleView("权限状态"),
                buildKeyValueRowView(label: "LCU 运行时", value: permLcuRuntimeValue, state: permLcuRuntimeState),
                buildKeyValueRowView(label: "辅助功能 / 录屏", value: permLcuTccValue, state: permLcuTccState),
                buildKeyValueRowView(label: "AppleScript 自动化", value: permAutoValue, state: permAutoState),
                buildSectionTitleView("系统环境"),
                buildKeyValueRowView(label: "uv", value: envUvValue, state: envUvState),
                buildKeyValueRowView(label: "LCU (GUI)", value: envLcuValue, state: envLcuState),
                buildKeyValueRowView(label: "Cloudflare 隧道", value: envTunnelValue, state: envTunnelState),
                buildKeyValueRowView(label: "基础工具", value: envToolsValue, state: envToolsState),
                buildKeyValueRowView(label: "Agent CLI", value: envAgentsValue, state: envAgentsState),
            ]
            let totalHeight = views.reduce(CGFloat(16.0)) { $0 + $1.frame.height }
            let container = NSView(frame: NSRect(x: 0, y: 0, width: kMenuContentWidth, height: totalHeight))
            container.wantsLayer = true
            container.layer?.backgroundColor = bgColor.cgColor
            container.layer?.cornerRadius = 10.0

            var y = totalHeight - 8.0
            for v in views {
                y -= v.frame.height
                v.frame = NSRect(x: 0, y: y, width: kMenuContentWidth, height: v.frame.height)
                container.addSubview(v)
            }

            let appearance = NSAppearance(named: appName)
            container.appearance = appearance

            let scale = 2
            guard let rep = NSBitmapImageRep(
                bitmapDataPlanes: nil,
                pixelsWide: Int(kMenuContentWidth) * scale,
                pixelsHigh: Int(totalHeight) * scale,
                bitsPerSample: 8,
                samplesPerPixel: 4,
                hasAlpha: true,
                isPlanar: false,
                colorSpaceName: .deviceRGB,
                bytesPerRow: 0,
                bitsPerPixel: 0
            ) else { continue }
            rep.size = container.bounds.size
            if let appearance {
                appearance.performAsCurrentDrawingAppearance {
                    container.cacheDisplay(in: container.bounds, to: rep)
                }
            } else {
                container.cacheDisplay(in: container.bounds, to: rep)
            }
            if let png = rep.representation(using: .png, properties: [:]) {
                try? png.write(to: outDir.appendingPathComponent(filename))
            }
        }
    }

    @objc private func selectModeAuto() {
        Self.dgBinOverride = nil
        appState.mode = .auto
        saveAppState(appState)
        actionRestartGateway()
    }

    @objc private func selectModeDev() {
        Self.dgBinOverride = nil
        appState.mode = .dev
        saveAppState(appState)
        actionRestartGateway()
    }

    @objc private func selectModeBundled() {
        Self.dgBinOverride = nil
        appState.mode = .bundled
        saveAppState(appState)
        actionRestartGateway()
    }

    @objc private func chooseDevRepoFolder() {
        NSApp.activate(ignoringOtherApps: true)
        let panel = NSOpenPanel()
        panel.title = "选择 device-gateway 开发仓库根目录"
        panel.canChooseFiles = false
        panel.canChooseDirectories = true
        panel.allowsMultipleSelection = false
        if panel.runModal() == .OK, let url = panel.url {
            Self.dgBinOverride = nil
            appState.devRepoPath = url.path
            appState.mode = .dev
            saveAppState(appState)
            actionRestartGateway()
        }
    }

    @objc private func actionStartGateway() {
        startOrBootstrapGateway()
    }

    @objc private func actionRestartGateway() {
        stopChildProcessSynchronously()
        startOrBootstrapGateway()
    }

    @objc private func actionStopGateway() {
        stopChildProcessSynchronously()
    }

    @objc private func actionRequestPermissions() {
        let autoState = permAutoState

        NSApp.activate(ignoringOtherApps: true)
        workerQueue.async { [weak self] in
            if autoState == .warn {
                _ = runQuickCommand(
                    "/usr/bin/osascript",
                    args: ["-e", "tell application id \"com.apple.finder\" to get name"]
                )
                _ = runQuickCommand(
                    "/usr/bin/osascript",
                    args: ["-e", "tell application id \"com.apple.systemevents\" to get name"]
                )
                let runningIds = Set(NSWorkspace.shared.runningApplications.compactMap { $0.bundleIdentifier })
                if runningIds.contains("com.apple.Safari") {
                    _ = runQuickCommand(
                        "/usr/bin/osascript",
                        args: ["-e", "tell application id \"com.apple.Safari\" to get name"]
                    )
                }
            } else if autoState == .bad {
                DispatchQueue.main.async {
                    if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_Automation") {
                        NSWorkspace.shared.open(url)
                    }
                }
            }
            self?.probeHostEnvironment()
        }
    }

    @objc private func actionOpenPrivacyAccessibility() {
        if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility") {
            NSWorkspace.shared.open(url)
        }
    }

    @objc private func actionOpenPrivacyScreenCapture() {
        if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture") {
            NSWorkspace.shared.open(url)
        }
    }

    @objc private func actionOpenPrivacyAutomation() {
        if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_Automation") {
            NSWorkspace.shared.open(url)
        }
    }

    @objc private func actionOpenPrivacyFiles() {
        if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_FilesAndFolders") {
            NSWorkspace.shared.open(url)
        }
    }

    @objc private func actionRefreshProbe() {
        probeHostEnvironment()
        refreshLiveTelemetry()
    }

    @objc private func actionRevealLcu() {
        let fm = FileManager.default
        let home = fm.homeDirectoryForCurrentUser.path
        var candidates: [String] = []
        if let lcuAppPath, !lcuAppPath.isEmpty {
            candidates.append(lcuAppPath)
        }
        candidates.append("\(home)/.local/share/lcu/current")
        for candidate in candidates where fm.fileExists(atPath: candidate) {
            NSWorkspace.shared.selectFile(candidate, inFileViewerRootedAtPath: "")
            return
        }
        actionRefreshProbe()
    }

    @objc private func actionCopyMcpUrl() {
        let cfg = loadGatewayConfigSummary(portOverride: Self.portOverride)
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(cfg.mcpUrl, forType: .string)
    }

    @objc private func actionOpenAudit() {
        let cfg = loadGatewayConfigSummary(portOverride: Self.portOverride)
        if let url = URL(string: cfg.auditUrl) {
            NSWorkspace.shared.open(url)
        }
    }

    @objc private func actionResetPassword() {
        let dgBin: String
        if activeModeIsDev(), let repo = resolvedDevRepoURL() {
            dgBin = repo.appendingPathComponent(".venv/bin/dg").path
        } else {
            dgBin = dgHomeDir().appendingPathComponent("runtime/.venv/bin/dg").path
        }
        guard FileManager.default.isExecutableFile(atPath: dgBin) else {
            NSApp.activate(ignoringOtherApps: true)
            let alert = NSAlert()
            alert.messageText = "尚未初始化网关运行时"
            alert.informativeText = "请先启动网关完成环境初始化后再重置密码。"
            alert.runModal()
            return
        }
        var env = ProcessInfo.processInfo.environment
        env["DG_HOME"] = dgHomeDir().path
        env["PATH"] = buildEnrichedPath(extraBin: URL(fileURLWithPath: dgBin).deletingLastPathComponent().path)
        let (rc, out) = runQuickCommand(dgBin, args: ["set-password", "--generate"], env: env)
        guard rc == 0 else {
            NSApp.activate(ignoringOtherApps: true)
            let alert = NSAlert()
            alert.messageText = "重置密码失败"
            alert.informativeText = out
            alert.runModal()
            return
        }
        var newPw = ""
        for line in out.components(separatedBy: .newlines) {
            if let r = line.range(of: "Owner password:") {
                newPw = line[r.upperBound...].trimmingCharacters(in: .whitespaces)
            }
        }
        if !newPw.isEmpty {
            NSPasteboard.general.clearContents()
            NSPasteboard.general.setString(newPw, forType: .string)
            NSApp.activate(ignoringOtherApps: true)
            let alert = NSAlert()
            alert.messageText = "已生成新 Owner 密码并复制到剪贴板"
            alert.informativeText = "新密码：\(newPw)\n已立即生效（用于 /approve 与 /audit 解锁）。"
            alert.runModal()
        }
    }

    @objc private func actionOpenDgHome() {
        let home = dgHomeDir()
        try? FileManager.default.createDirectory(at: home, withIntermediateDirectories: true)
        NSWorkspace.shared.open(home)
    }

    @objc private func actionOpenLogs() {
        let errLog = dgHomeDir().appendingPathComponent("logs/dg-server.err.log")
        NSWorkspace.shared.open(errLog)
    }

    // MARK: - LaunchAgent Autostart Management

    private func launchAgentPlistURL() -> URL {
        FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/LaunchAgents/\(kAppLabel).plist")
    }

    private func isLaunchAgentInstalled() -> Bool {
        FileManager.default.fileExists(atPath: launchAgentPlistURL().path)
    }

    @objc private func actionToggleAutostart() {
        let fm = FileManager.default
        let plistUrl = launchAgentPlistURL()
        let uid = getuid()
        let target = "gui/\(uid)/\(kAppLabel)"

        if isLaunchAgentInstalled() {
            stopChildProcessSynchronously()
            _ = runQuickCommand("/bin/launchctl", args: ["bootout", target])
            try? fm.removeItem(at: plistUrl)
            rebuildMenu()
            return
        }

        guard let exePath = Bundle.main.executablePath else { return }
        let home = dgHomeDir()
        let logsDir = home.appendingPathComponent("logs", isDirectory: true)
        try? fm.createDirectory(at: logsDir, withIntermediateDirectories: true)
        try? fm.createDirectory(at: plistUrl.deletingLastPathComponent(), withIntermediateDirectories: true)

        let workDir = resolvedDevRepoURL()?.path ?? home.path
        let plistDict: [String: Any] = [
            "Label": kAppLabel,
            "AssociatedBundleIdentifiers": [kAppLabel],
            "ProgramArguments": [exePath],
            "WorkingDirectory": workDir,
            "RunAtLoad": true,
            "KeepAlive": ["SuccessfulExit": false],
            "ThrottleInterval": 10,
            "StandardOutPath": logsDir.appendingPathComponent("dg-server.out.log").path,
            "StandardErrorPath": logsDir.appendingPathComponent("dg-server.err.log").path,
            "EnvironmentVariables": [
                "DG_HOME": home.path,
                "PATH": buildEnrichedPath(),
            ],
        ]
        if let data = try? PropertyListSerialization.data(fromPropertyList: plistDict, format: .xml, options: 0) {
            try? data.write(to: plistUrl, options: .atomic)
            // Wait if current GUI instance owns port 7788 so LaunchAgent can take over cleanly
            stopChildProcessSynchronously()
            _ = runQuickCommand("/bin/launchctl", args: ["bootout", target])
            Thread.sleep(forTimeInterval: 0.4)
            _ = runQuickCommand("/bin/launchctl", args: ["bootstrap", "gui/\(uid)", plistUrl.path])
            NSApp.terminate(nil)
        }
    }

    @objc private func actionQuit() {
        shuttingDown = true
        NSApp.terminate(nil)
    }

    private func presentInitialPasswordAlert(password: String) {
        NSApp.activate(ignoringOtherApps: true)
        let alert = NSAlert()
        alert.messageText = "DeviceGateway 初始化完成"
        alert.informativeText = "首次启动已自动生成 Owner 密码：\n\n\(password)\n\n（用于浏览器 /approve 授权与 /audit 控制台登录）"
        alert.addButton(withTitle: "复制密码并确定")
        if alert.runModal() == .alertFirstButtonReturn {
            NSPasteboard.general.clearContents()
            NSPasteboard.general.setString(password, forType: .string)
        }
    }
}
