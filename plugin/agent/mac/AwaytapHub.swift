// Awaytap Hub — petite app de la barre de menus macOS.
//
// Maintenir ⌃⌥Espace : enregistre le micro. Relâcher : transcrit en local
// (`awaytap transcribe`), affiche le texte 2 s (Échap pour annuler), puis
// l'envoie dans la session courante (`awaytap send`).
//
// C'est le « bouton + micro » du futur bracelet, simulé au clavier. Plus tard,
// cette même app recevra l'audio du bracelet en Bluetooth (CoreBluetooth).
//
// Test sans micro : Awaytap.app/Contents/MacOS/Awaytap --simulate fichier.wav

import AppKit
import AVFoundation
import Carbon.HIToolbox
import CoreBluetooth
import ServiceManagement

let awaytapHome = ProcessInfo.processInfo.environment["AWAYTAP_HOME"] ?? (NSHomeDirectory() + "/.awaytap")
/// The copy of Awaytap inside the downloaded app (Contents/Resources/awaytap), absent in a local build.
let bundledCopy: URL? = Bundle.main.resourceURL.map { $0.appendingPathComponent("awaytap") }
    .flatMap { FileManager.default.fileExists(atPath: $0.appendingPathComponent("VERSION").path) ? $0 : nil }
/// A local build (installer) names its awaytap command; the downloaded app uses ~/.awaytap/app.
let cliPath = Bundle.main.object(forInfoDictionaryKey: "AwaytapCLI") as? String ?? (awaytapHome + "/app/bin/awaytap")
let sendDelay: TimeInterval = 2.0
let bandSendTimeout: TimeInterval = 60  // transcription du bracelet non envoyée : abandonnée après 60 s

// MARK: - Appel de la ligne de commande Python

func runCLI(_ args: [String]) -> (code: Int32, output: String) {
    let p = Process()
    p.executableURL = URL(fileURLWithPath: cliPath)
    p.arguments = args
    var env = ProcessInfo.processInfo.environment
    // Une app lancée depuis le Finder a un PATH minimal : on ajoute Homebrew.
    env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:" + (env["PATH"] ?? "")
    p.environment = env
    let pipe = Pipe()
    p.standardOutput = pipe
    p.standardError = pipe
    do { try p.run() } catch { return (-1, "\(error)") }
    let data = pipe.fileHandleForReading.readDataToEndOfFile()
    p.waitUntilExit()
    return (p.terminationStatus, String(data: data, encoding: .utf8) ?? "")
}

// MARK: - Bandeau affiché en haut de l'écran

final class Overlay {
    private let panel: NSPanel
    private let label: NSTextField
    private var hideWork: DispatchWorkItem?
    private let width: CGFloat = 560

    init() {
        panel = NSPanel(contentRect: NSRect(x: 0, y: 0, width: 560, height: 60),
                        styleMask: [.nonactivatingPanel, .borderless], backing: .buffered, defer: false)
        panel.level = .statusBar
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = true
        panel.ignoresMouseEvents = true
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]

        let bg = NSVisualEffectView(frame: panel.contentView!.bounds)
        bg.material = .hudWindow
        bg.state = .active
        bg.wantsLayer = true
        bg.layer?.cornerRadius = 14
        bg.autoresizingMask = [.width, .height]

        label = NSTextField(wrappingLabelWithString: "")
        label.font = .systemFont(ofSize: 15, weight: .medium)
        label.alignment = .center
        label.autoresizingMask = [.width, .height]
        bg.addSubview(label)
        panel.contentView = bg
    }

    func show(_ text: String, hideAfter: TimeInterval? = nil) {
        label.stringValue = text
        let textHeight = label.sizeThatFits(NSSize(width: width - 32, height: 400)).height
        let height = max(52, textHeight + 28)
        if let f = NSScreen.main?.visibleFrame {
            panel.setFrame(NSRect(x: f.midX - width / 2, y: f.maxY - height - 20, width: width, height: height),
                           display: true)
        }
        label.frame = NSRect(x: 16, y: 14, width: width - 32, height: textHeight)
        panel.orderFrontRegardless()

        hideWork?.cancel()
        if let delay = hideAfter {
            let work = DispatchWorkItem { [weak self] in self?.panel.orderOut(nil) }
            hideWork = work
            DispatchQueue.main.asyncAfter(deadline: .now() + delay, execute: work)
        }
    }
}

// MARK: - Raccourcis clavier globaux (Carbon : pas besoin de permission d'accessibilité)

enum HotKeys {
    static var handlers: [UInt32: (Bool) -> Void] = [:]
    static var refs: [UInt32: EventHotKeyRef] = [:]

    static func install() {
        var types = [
            EventTypeSpec(eventClass: OSType(kEventClassKeyboard), eventKind: UInt32(kEventHotKeyPressed)),
            EventTypeSpec(eventClass: OSType(kEventClassKeyboard), eventKind: UInt32(kEventHotKeyReleased)),
        ]
        InstallEventHandler(GetApplicationEventTarget(), { _, event, _ in
            var hk = EventHotKeyID()
            GetEventParameter(event, EventParamName(kEventParamDirectObject), EventParamType(typeEventHotKeyID),
                              nil, MemoryLayout<EventHotKeyID>.size, nil, &hk)
            let pressed = GetEventKind(event) == UInt32(kEventHotKeyPressed)
            HotKeys.handlers[hk.id]?(pressed)
            return noErr
        }, 2, &types, nil, nil)
    }

    @discardableResult
    static func register(id: UInt32, keyCode: Int, modifiers: Int, _ handler: @escaping (Bool) -> Void) -> Bool {
        var ref: EventHotKeyRef?
        let hkID = EventHotKeyID(signature: OSType(0x434B_5054), id: id)  // 'CKPT'
        let status = RegisterEventHotKey(UInt32(keyCode), UInt32(modifiers), hkID,
                                         GetApplicationEventTarget(), 0, &ref)
        guard status == noErr, let r = ref else { return false }
        refs[id] = r
        handlers[id] = handler
        return true
    }

    static func unregister(id: UInt32) {
        if let r = refs.removeValue(forKey: id) { UnregisterEventHotKey(r) }
        handlers[id] = nil
    }
}

// MARK: - Enregistrement micro (WAV 16 kHz mono, le format attendu par Whisper)

final class Recorder {
    private var recorder: AVAudioRecorder?
    private var url: URL?

    func start() -> Bool {
        let url = FileManager.default.temporaryDirectory
            .appendingPathComponent("awaytap-\(UUID().uuidString).wav")
        let settings: [String: Any] = [
            AVFormatIDKey: kAudioFormatLinearPCM,
            AVSampleRateKey: 16000.0,
            AVNumberOfChannelsKey: 1,
            AVLinearPCMBitDepthKey: 16,
            AVLinearPCMIsFloatKey: false,
            AVLinearPCMIsBigEndianKey: false,
        ]
        guard let r = try? AVAudioRecorder(url: url, settings: settings), r.record() else { return false }
        recorder = r
        self.url = url
        return true
    }

    func stop() -> URL? {
        recorder?.stop()
        recorder = nil
        defer { url = nil }
        return url
    }
}

// MARK: - Audio du bracelet : IMA-ADPCM (identique à agent/awaytap/adpcm.py et firmware/…/adpcm.h)

enum ADPCM {
    static let indexTable = [-1, -1, -1, -1, 2, 4, 6, 8, -1, -1, -1, -1, 2, 4, 6, 8]
    static let stepTable = [
        7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31, 34, 37, 41, 45,
        50, 55, 60, 66, 73, 80, 88, 97, 107, 118, 130, 143, 157, 173, 190, 209, 230,
        253, 279, 307, 337, 371, 408, 449, 494, 544, 598, 658, 724, 796, 876, 963,
        1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066, 2272, 2499, 2749, 3024, 3327,
        3660, 4026, 4428, 4871, 5358, 5894, 6484, 7132, 7845, 8630, 9493, 10442,
        11487, 12635, 13899, 15289, 16818, 18500, 20350, 22385, 24623, 27086, 29794, 32767,
    ]
    static let samplesPerPacket = 480

    /// Paquets BLE → PCM 16 bits ; un paquet perdu (trou de séquence) devient du silence.
    static func decode(_ packets: [Data]) -> [Int16] {
        var out: [Int16] = []
        var expected = 0
        for packet in packets {
            let b = [UInt8](packet)
            guard b.count >= 4 else { continue }
            let seq = Int(b[0])
            var pred = Int(Int16(bitPattern: UInt16(b[1]) | (UInt16(b[2]) << 8)))
            var index = min(88, Int(b[3]))
            let missing = (seq - expected) & 0xFF
            out.append(contentsOf: repeatElement(Int16(0), count: missing * samplesPerPacket))
            expected = (seq + 1) & 0xFF
            for byte in b[4...] {
                for code in [Int(byte & 0x0F), Int(byte >> 4)] {
                    let step = stepTable[index]
                    var vpdiff = step >> 3
                    if code & 4 != 0 { vpdiff += step }
                    if code & 2 != 0 { vpdiff += step >> 1 }
                    if code & 1 != 0 { vpdiff += step >> 2 }
                    pred = code & 8 != 0 ? pred - vpdiff : pred + vpdiff
                    pred = max(-32768, min(32767, pred))
                    index = max(0, min(88, index + indexTable[code]))
                    out.append(Int16(pred))
                }
            }
        }
        return out
    }

    static func wav(_ samples: [Int16], rate: UInt32 = 16000) -> Data {
        var d = Data()
        func u32(_ v: UInt32) { var x = v.littleEndian; d.append(Data(bytes: &x, count: 4)) }
        func u16(_ v: UInt16) { var x = v.littleEndian; d.append(Data(bytes: &x, count: 2)) }
        let dataSize = UInt32(samples.count * 2)
        d.append("RIFF".data(using: .ascii)!); u32(36 + dataSize)
        d.append("WAVEfmt ".data(using: .ascii)!); u32(16); u16(1); u16(1); u32(rate); u32(rate * 2); u16(2); u16(16)
        d.append("data".data(using: .ascii)!); u32(dataSize)
        samples.withUnsafeBufferPointer { d.append(Data(buffer: $0)) }  // little-endian sur Apple Silicon
        return d
    }
}

// MARK: - Bracelet Bluetooth (voir docs/bracelet-protocol.md)

final class Band: NSObject, CBCentralManagerDelegate, CBPeripheralDelegate {
    static func uuid(_ suffix: String) -> CBUUID { CBUUID(string: "C0C1D000-7C5E-4D1A-9B2E-5F3A8E6B" + suffix) }
    static let service = uuid("0001"), eventUUID = uuid("0002"), audioUUID = uuid("0003")
    static let hapticUUID = uuid("0004"), stateUUID = uuid("0005")
    enum Event: UInt8 { case pttDown = 1, pttUp = 2, approve = 3, denyOrStop = 4, battery = 5, send = 6 }
    enum Haptic: UInt8 { case done = 1, permission = 2, tick = 3, error = 4 }

    var onEvent: ((Event) -> Void)?
    var onAudio: ((URL) -> Void)?
    var onStatus: ((String) -> Void)?
    private(set) var isConnected = false
    private var central: CBCentralManager?
    private var peripheral: CBPeripheral?
    private var hapticChar: CBCharacteristic?
    private var stateChar: CBCharacteristic?
    private var packets: [Data] = []
    private var listening = false
    private let savedKey = "bandIdentifier"

    /// Démarre le Bluetooth (macOS demande l'autorisation à ce moment-là seulement).
    func start() {
        if central == nil { central = CBCentralManager(delegate: self, queue: .main) }
    }

    func haptic(_ h: Haptic) { write(h.rawValue, to: hapticChar) }
    func sendState(_ s: UInt8) { write(s, to: stateChar) }

    private func write(_ byte: UInt8, to c: CBCharacteristic?) {
        guard let c = c, let p = peripheral, isConnected else { return }
        p.writeValue(Data([byte]), for: c, type: .withResponse)
    }

    func centralManagerDidUpdateState(_ central: CBCentralManager) {
        guard central.state == .poweredOn else {
            onStatus?(central.state == .unauthorized ? "Bluetooth blocked: System Settings › Privacy › Bluetooth"
                                                     : "Bluetooth unavailable")
            return
        }
        // On ne se reconnecte qu'au bracelet déjà appairé ; sinon on cherche le service Awaytap.
        if let saved = UserDefaults.standard.string(forKey: savedKey), let id = UUID(uuidString: saved),
           let known = central.retrievePeripherals(withIdentifiers: [id]).first {
            connect(known)
        } else {
            onStatus?("Looking for the wristband…")
            central.scanForPeripherals(withServices: [Band.service])
        }
    }

    private func connect(_ p: CBPeripheral) {
        peripheral = p
        p.delegate = self
        central?.connect(p)
    }

    func centralManager(_ central: CBCentralManager, didDiscover p: CBPeripheral,
                        advertisementData: [String: Any], rssi: NSNumber) {
        central.stopScan()
        connect(p)
    }

    func centralManager(_ central: CBCentralManager, didConnect p: CBPeripheral) {
        isConnected = true
        UserDefaults.standard.set(p.identifier.uuidString, forKey: savedKey)
        onStatus?("Wristband connected")
        p.discoverServices([Band.service])
    }

    func centralManager(_ central: CBCentralManager, didDisconnectPeripheral p: CBPeripheral, error: Error?) {
        isConnected = false
        listening = false
        onStatus?("Wristband disconnected")
        central.connect(p)  // reconnexion automatique dès qu'il revient à portée
    }

    func peripheral(_ p: CBPeripheral, didDiscoverServices error: Error?) {
        for s in p.services ?? [] where s.uuid == Band.service { p.discoverCharacteristics(nil, for: s) }
    }

    func peripheral(_ p: CBPeripheral, didDiscoverCharacteristicsFor s: CBService, error: Error?) {
        for c in s.characteristics ?? [] {
            switch c.uuid {
            case Band.eventUUID, Band.audioUUID: p.setNotifyValue(true, for: c)
            case Band.hapticUUID: hapticChar = c
            case Band.stateUUID: stateChar = c
            default: break
            }
        }
    }

    func peripheral(_ p: CBPeripheral, didUpdateValueFor c: CBCharacteristic, error: Error?) {
        guard let data = c.value, !data.isEmpty else { return }
        if c.uuid == Band.audioUUID {
            if listening { packets.append(data) }
            return
        }
        guard c.uuid == Band.eventUUID, let event = Event(rawValue: data[data.startIndex]) else { return }
        switch event {
        case .pttDown:
            packets = []
            listening = true
        case .pttUp:
            listening = false
            let url = FileManager.default.temporaryDirectory
                .appendingPathComponent("awaytap-band-\(UUID().uuidString).wav")
            try? ADPCM.wav(ADPCM.decode(packets)).write(to: url)
            packets = []
            onAudio?(url)
        default: break
        }
        onEvent?(event)
    }
}

// MARK: - Suivi des sessions (lit ~/.awaytap/run/*.json, écrit par les lanceurs)

struct SessionInfo {
    let id: String
    let state: String
    let pending: String?
    let cwd: String
    let lastActive: Double
    var folder: String { (cwd as NSString).lastPathComponent }
}

func readSessions() -> [SessionInfo] {
    let home = ProcessInfo.processInfo.environment["AWAYTAP_HOME"] ?? (NSHomeDirectory() + "/.awaytap")
    let dir = home + "/run"
    let files = (try? FileManager.default.contentsOfDirectory(atPath: dir)) ?? []
    var sessions: [SessionInfo] = []
    for f in files where f.hasSuffix(".json") {
        guard let data = FileManager.default.contents(atPath: dir + "/" + f),
              let o = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let id = o["id"] as? String, let pid = o["pid"] as? Int32,
              kill(pid, 0) == 0 || errno == EPERM else { continue }
        let outdated = (o["protocol"] as? Int) != 2  // registry.PROTOCOL_VERSION
        sessions.append(SessionInfo(id: id, state: outdated ? "outdated" : (o["state"] as? String ?? "starting"),
                                    pending: o["pending"] as? String, cwd: o["cwd"] as? String ?? "",
                                    lastActive: o["last_active"] as? Double ?? 0))
    }
    return sessions.sorted { $0.lastActive > $1.lastActive }
}

/// Projets privés (~/.awaytap/privacy.json, écrit par `awaytap privacy`).
func readPrivacy() -> (exclude: [String], mask: Bool) {
    let home = ProcessInfo.processInfo.environment["AWAYTAP_HOME"] ?? (NSHomeDirectory() + "/.awaytap")
    guard let data = FileManager.default.contents(atPath: home + "/privacy.json"),
          let o = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return ([], false) }
    return ((o["exclude"] as? [String]) ?? [], (o["mask_names"] as? Bool) ?? false)
}

// MARK: - App principale

final class AwaytapHub: NSObject, NSApplicationDelegate {
    enum State { case idle, recording, transcribing, pending }

    private let overlay = Overlay()
    private let recorder = Recorder()
    private var statusItem: NSStatusItem!
    private var state = State.idle
    private var pendingText = ""
    private var sendWork: DispatchWorkItem?
    private let dictateKey: UInt32 = 1
    private let cancelKey: UInt32 = 2
    private let approveKey: UInt32 = 3
    private let denyKey: UInt32 = 4

    private var known: [String: String] = [:]       // id de session → dernier état vu
    private var permissionShown: String?            // session dont la demande est affichée
    private var menuSignature = ""

    private let band = Band()
    private let speech = AVSpeechSynthesizer()
    private let speakKey = "speakPermissionRequests"
    private var appServer: Process?
    private let appURL = URL(string: "http://127.0.0.1:47800")!
    private var bandStatus = "Wristband: not connected"
    /// Le bracelet n'est pas sorti : le Bluetooth reste caché, sauf pour qui développe le prototype
    /// (`defaults write dev.awaytap.hub bandDeveloper -bool YES`, puis relancer Awaytap).
    private var bandDeveloper: Bool { UserDefaults.standard.bool(forKey: "bandDeveloper") }
    private let bandPage = URL(string: "https://awaytap.com/wristband.html")!
    private var bandListening = false
    private var lastBandState: UInt8 = 255

    func applicationDidFinishLaunching(_ notification: Notification) {
        if offerMoveToApplications() { return }
        let firstSetup = setupFromBundle()
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        setIcon("mic")
        rebuildMenu([])
        setupBand()
        startAppServer()
        if !CommandLine.arguments.contains("--simulate") {
            startWhisperServer()
            startSync()
        }
        for sig in [SIGTERM, SIGINT, SIGHUP] {
            signal(sig, SIG_IGN)
            let source = DispatchSource.makeSignalSource(signal: sig, queue: .main)
            source.setEventHandler { NSApp.terminate(nil) }  // → applicationWillTerminate
            source.resume()
            signalSources.append(source)
        }

        HotKeys.install()
        let shortcuts: [(UInt32, Int, String, (Bool) -> Void)] = [
            (dictateKey, kVK_Space, "⌃⌥Espace", { [weak self] p in self?.onDictateKey(pressed: p) }),
            (approveKey, kVK_Return, "⌃⌥↩", { [weak self] p in if p { self?.runAction("approve") } }),
            (denyKey, kVK_Delete, "⌃⌥⌫", { [weak self] p in if p { self?.runAction("deny-or-stop") } }),
        ]
        let taken = shortcuts.filter {
            !HotKeys.register(id: $0.0, keyCode: $0.1, modifiers: controlKey | optionKey, $0.3)
        }.map { $0.2 }
        if !taken.isEmpty {
            overlay.show("Shortcut already used by another app: \(taken.joined(separator: ", "))", hideAfter: 4)
        }

        // Suivi des sessions : ce que le bracelet traduira en vibrations.
        Timer.scheduledTimer(withTimeInterval: 0.4, repeats: true) { [weak self] _ in self?.pollSessions() }

        if firstSetup == .fresh { DispatchQueue.main.async { [weak self] in self?.welcome() } }

        let args = CommandLine.arguments
        if let i = args.firstIndex(of: "--simulate"), i + 1 < args.count {
            handleAudio(URL(fileURLWithPath: args[i + 1]), simulate: true)
        } else {
            AVCaptureDevice.requestAccess(for: .audio) { _ in }
        }
    }

    // MARK: - Downloaded app: move to Applications, install its copy, welcome

    enum SetupResult { case none, fresh, updated, failed }

    /// Opened straight from the DMG (or from a quarantined copy macOS runs from a random path):
    /// offer to copy itself into Applications and relaunch from there. True when quitting.
    private func offerMoveToApplications() -> Bool {
        let path = Bundle.main.bundlePath
        guard bundledCopy != nil, path.hasPrefix("/Volumes/") || path.contains("/AppTranslocation/") else { return false }
        NSApp.activate(ignoringOtherApps: true)
        let alert = NSAlert()
        alert.messageText = "Move Awaytap to your Applications folder?"
        alert.informativeText = "Awaytap is running from the disk image. It needs to be in Applications to keep working after you eject it."
        alert.addButton(withTitle: "Move to Applications")
        alert.addButton(withTitle: "Quit")
        guard alert.runModal() == .alertFirstButtonReturn else { NSApp.terminate(nil); return true }
        let fm = FileManager.default
        let system = "/Applications"
        let folder = fm.isWritableFile(atPath: system) ? system : NSHomeDirectory() + "/Applications"
        let dest = URL(fileURLWithPath: folder).appendingPathComponent("Awaytap.app")
        do {
            try fm.createDirectory(atPath: folder, withIntermediateDirectories: true)
            if fm.fileExists(atPath: dest.path) { try fm.removeItem(at: dest) }
            try fm.copyItem(at: URL(fileURLWithPath: path), to: dest)
        } catch {
            let fail = NSAlert()
            fail.messageText = "Awaytap couldn't be moved"
            fail.informativeText = "Drag Awaytap into your Applications folder in the Finder, then open it from there.\n\n\(error.localizedDescription)"
            fail.runModal()
            NSApp.terminate(nil)
            return true
        }
        let config = NSWorkspace.OpenConfiguration()
        config.createsNewApplicationInstance = true
        NSWorkspace.shared.openApplication(at: dest, configuration: config) { _, _ in
            DispatchQueue.main.async { NSApp.terminate(nil) }
        }
        return true
    }

    /// Installs or updates ~/.awaytap/app from the copy inside the app when it's newer, and links the
    /// awaytap command (what the one-line installer does). Skipped in a local build.
    private func setupFromBundle() -> SetupResult {
        guard let src = bundledCopy else { return .none }
        let read = { (url: URL) in (try? String(contentsOf: url, encoding: .utf8))?.trimmingCharacters(in: .whitespacesAndNewlines) }
        guard let mine = read(src.appendingPathComponent("VERSION")) else { return .none }
        let installed = read(URL(fileURLWithPath: awaytapHome + "/app/VERSION"))
        if let installed = installed, !isNewer(mine, than: installed) { return .none }
        let p = Process()
        p.executableURL = src.appendingPathComponent("bin/awaytap")
        p.arguments = ["setup-app", src.path]
        var env = ProcessInfo.processInfo.environment
        env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:" + (env["PATH"] ?? "")
        p.environment = env
        let pipe = Pipe()
        p.standardOutput = pipe
        p.standardError = pipe
        do { try p.run() } catch { return report(setupError: "\(error)") }
        let data = pipe.fileHandleForReading.readDataToEndOfFile()
        p.waitUntilExit()
        let out = String(data: data, encoding: .utf8) ?? ""
        guard p.terminationStatus == 0 else { return report(setupError: out) }
        return installed == nil ? .fresh : .updated
    }

    private func isNewer(_ a: String, than b: String) -> Bool {
        let n = { (v: String) in v.split(whereSeparator: { !$0.isNumber }).compactMap { Int($0) } }
        let x = n(a), y = n(b)
        for i in 0..<max(x.count, y.count) {
            let l = i < x.count ? x[i] : 0, r = i < y.count ? y[i] : 0
            if l != r { return l > r }
        }
        return false
    }

    private func report(setupError output: String) -> SetupResult {
        var detail = output
        if let data = output.data(using: .utf8),
           let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
           let e = obj["error"] as? String { detail = e }
        NSApp.activate(ignoringOtherApps: true)
        let alert = NSAlert()
        alert.messageText = "Awaytap couldn't finish setting up"
        alert.informativeText = detail.isEmpty
            ? "Awaytap needs Apple's Command Line Tools. Open Terminal, run xcode-select --install, then open Awaytap again."
            : detail
        alert.runModal()
        return .failed
    }

    private func welcome() {
        NSApp.activate(ignoringOtherApps: true)
        let alert = NSAlert()
        alert.messageText = "Awaytap is ready"
        alert.informativeText = """
            Awaytap lives in your menu bar.

            In your terminal, start Claude Code with:  awaytap claude

            To approve from your Apple Watch or iPhone on any network, connect this Mac to your account.
            """
        alert.addButton(withTitle: "Connect my account")
        alert.addButton(withTitle: "Later")
        if alert.runModal() == .alertFirstButtonReturn {
            DispatchQueue.global().async { _ = runCLI(["link"]) }
        }
    }

    private func setIcon(_ symbol: String) {
        statusItem.button?.image = NSImage(systemSymbolName: symbol, accessibilityDescription: "Awaytap")
    }

    /// Icône au repos : reflète l'état des sessions quand on ne dicte pas.
    private func restingIcon(_ sessions: [SessionInfo]) -> String {
        if sessions.contains(where: { $0.state == "permission" }) { return "exclamationmark.bubble.fill" }
        if sessions.contains(where: { $0.state == "working" }) { return "ellipsis.bubble" }
        return "mic"
    }

    private func rebuildMenu(_ sessions: [SessionInfo]) {
        let labels = ["starting": "starting", "idle": "waiting for your prompt", "working": "working",
                      "permission": "waiting for your approval", "ended": "ended",
                      "outdated": "old version: restart it"]
        let menu = NSMenu()
        if sessions.isEmpty {
            menu.addItem(withTitle: "No session — run “awaytap claude”", action: nil, keyEquivalent: "")
        }
        for (i, s) in sessions.enumerated() {
            var title = "\(i == 0 ? "● " : "   ")\(s.folder) — \(labels[s.state] ?? s.state)"
            if s.state == "permission", let p = s.pending { title += " : \(p)" }
            menu.addItem(withTitle: title, action: nil, keyEquivalent: "")
        }
        menu.addItem(.separator())
        menu.addItem(withTitle: "⌃⌥Space (hold): dictate", action: nil, keyEquivalent: "")
        menu.addItem(withTitle: "⌃⌥↩: approve the permission", action: nil, keyEquivalent: "")
        menu.addItem(withTitle: "⌃⌥⌫: deny / stop the agent", action: nil, keyEquivalent: "")
        menu.addItem(.separator())
        let open = NSMenuItem(title: "Open the Awaytap app", action: #selector(openApp), keyEquivalent: "o")
        open.target = self
        menu.addItem(open)
        let speak = NSMenuItem(title: "Read requests out loud", action: #selector(toggleSpeak),
                               keyEquivalent: "")
        speak.target = self
        speak.state = UserDefaults.standard.bool(forKey: speakKey) ? .on : .off
        menu.addItem(speak)
        let login = NSMenuItem(title: "Open Awaytap at login", action: #selector(toggleLogin),
                               keyEquivalent: "")
        login.target = self
        login.state = SMAppService.mainApp.status == .enabled ? .on : .off
        menu.addItem(login)

        // Projets privés : ce que la synchro du compte a le droit de voir.
        let privacy = readPrivacy()
        let privacyMenu = NSMenu()
        if let folder = sessions.first?.folder, !folder.isEmpty {
            let excluded = privacy.exclude.contains(folder)
            let item = NSMenuItem(title: "Never sync “\(folder)”", action: #selector(toggleExclude(_:)),
                                  keyEquivalent: "")
            item.target = self
            item.representedObject = folder
            item.state = excluded ? .on : .off
            privacyMenu.addItem(item)
        }
        let mask = NSMenuItem(title: "Hide project names", action: #selector(toggleMask), keyEquivalent: "")
        mask.target = self
        mask.state = privacy.mask ? .on : .off
        privacyMenu.addItem(mask)
        if !privacy.exclude.isEmpty {
            privacyMenu.addItem(.separator())
            privacyMenu.addItem(withTitle: "Excluded: \(privacy.exclude.joined(separator: ", "))", action: nil, keyEquivalent: "")
        }
        let privacyItem = NSMenuItem(title: "Private projects", action: nil, keyEquivalent: "")
        menu.addItem(privacyItem)
        menu.setSubmenu(privacyMenu, for: privacyItem)
        menu.addItem(.separator())
        if bandDeveloper {
            menu.addItem(withTitle: bandStatus, action: nil, keyEquivalent: "")
            if !band.isConnected {
                let item = NSMenuItem(title: "Connect the wristband…", action: #selector(connectBand), keyEquivalent: "")
                item.target = self
                menu.addItem(item)
            }
        } else {
            let item = NSMenuItem(title: "Wristband: coming soon", action: #selector(openBandPage), keyEquivalent: "")
            item.target = self
            menu.addItem(item)
        }
        menu.addItem(.separator())
        menu.addItem(withTitle: "Quit Awaytap", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        statusItem.menu = menu
    }

    // MARK: App web locale

    /// Lance `awaytap app --no-open` en arrière-plan ; arrêté quand Awaytap quitte.
    private func startAppServer() {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: cliPath)
        p.arguments = ["app", "--no-open"]
        var env = ProcessInfo.processInfo.environment
        env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:" + (env["PATH"] ?? "")
        env["AWAYTAP_PARENT_PID"] = String(getpid())
        p.environment = env
        p.standardOutput = FileHandle.nullDevice
        p.standardError = FileHandle.nullDevice
        if (try? p.run()) != nil { appServer = p }
    }

    @objc private func openApp() { NSWorkspace.shared.open(appURL) }

    /// Ouverture au démarrage : activée uniquement quand tu cliques (macOS l'affiche dans Réglages › Ouverture).
    @objc private func toggleLogin() {
        do {
            if SMAppService.mainApp.status == .enabled {
                try SMAppService.mainApp.unregister()
                overlay.show("Awaytap won’t open at login anymore", hideAfter: 2)
            } else {
                try SMAppService.mainApp.register()
                overlay.show("Awaytap will open at login", hideAfter: 2)
            }
        } catch {
            overlay.show("Impossible : \(error.localizedDescription)", hideAfter: 4)
        }
        menuSignature = ""
    }

    /// Passe par `awaytap privacy` : une seule source de vérité pour la synchro et l'app.
    private func runPrivacy(_ args: [String], done message: String) {
        DispatchQueue.global(qos: .userInitiated).async {
            let r = runCLI(["privacy"] + args)
            DispatchQueue.main.async {
                self.overlay.show(r.code == 0 ? message : "Couldn’t change the setting", hideAfter: 3)
                self.menuSignature = ""  // reconstruit le menu (coches)
            }
        }
    }

    @objc private func toggleExclude(_ sender: NSMenuItem) {
        guard let folder = sender.representedObject as? String else { return }
        if readPrivacy().exclude.contains(folder) {
            runPrivacy(["include", folder], done: "“\(folder)” will be synced again")
        } else {
            runPrivacy(["exclude", folder], done: "“\(folder)” will never be synced")
        }
    }

    @objc private func toggleMask() {
        let on = !readPrivacy().mask
        runPrivacy(["mask", on ? "on" : "off"], done: on ? "Project names hidden in your account" : "Real project names are sent")
    }

    @objc private func toggleSpeak() {
        UserDefaults.standard.set(!UserDefaults.standard.bool(forKey: speakKey), forKey: speakKey)
        menuSignature = ""  // reconstruit le menu (coche)
    }

    /// Lit la demande à voix haute (dans tes écouteurs) : savoir ce qu'on valide sans écran.
    private func announce(_ session: SessionInfo) {
        guard UserDefaults.standard.bool(forKey: speakKey) else { return }
        let what = (session.pending ?? "an action").replacingOccurrences(of: " · ", with: ", ")
        let u = AVSpeechUtterance(string: "\(session.folder). Request: \(what)")
        u.voice = AVSpeechSynthesisVoice(language: "fr-FR")
        speech.stopSpeaking(at: .immediate)
        speech.speak(u)
    }

    /// Garde Whisper en mémoire (~0,8 s par prompt, pas de chargement à froid).
    private var whisperServer: Process?

    private func startWhisperServer() {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: cliPath)
        p.arguments = ["whisper-server"]
        var env = ProcessInfo.processInfo.environment
        env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:" + (env["PATH"] ?? "")
        env["AWAYTAP_PARENT_PID"] = String(getpid())
        p.environment = env
        p.standardOutput = FileHandle.nullDevice
        p.standardError = FileHandle.nullDevice
        if (try? p.run()) != nil { whisperServer = p }
    }

    /// Synchro facultative vers le compte (métadonnées seulement) : ne fait rien tant que
    /// ce Mac n'est pas relié avec `awaytap link`.
    private var syncProcess: Process?
    private var signalSources: [DispatchSourceSignal] = []

    private func startSync() {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: cliPath)
        p.arguments = ["sync", "--watch"]
        var env = ProcessInfo.processInfo.environment
        env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:" + (env["PATH"] ?? "")
        env["AWAYTAP_PARENT_PID"] = String(getpid())
        p.environment = env
        p.standardOutput = FileHandle.nullDevice
        p.standardError = FileHandle.nullDevice
        if (try? p.run()) != nil { syncProcess = p }
    }

    func applicationWillTerminate(_ notification: Notification) {
        appServer?.terminate()
        whisperServer?.terminate()
        syncProcess?.terminate()
    }

    // MARK: Bracelet

    @objc private func openBandPage() { NSWorkspace.shared.open(bandPage) }

    @objc private func connectBand() {
        guard bandDeveloper else { return openBandPage() }
        bandStatus = "Wristband: searching…"
        menuSignature = ""  // force la reconstruction du menu
        band.start()
    }

    private func setupBand() {
        band.onStatus = { [weak self] status in
            guard let self = self else { return }
            self.bandStatus = "Wristband: " + status.prefix(1).lowercased() + status.dropFirst()
            self.menuSignature = ""
            self.lastBandState = 255  // renvoie l'état au bracelet après reconnexion
        }
        band.onEvent = { [weak self] event in
            guard let self = self else { return }
            switch event {
            case .pttDown:
                if self.state == .pending { self.cancel() }  // micro tenu à nouveau : on réenregistre
                guard self.state == .idle else { return }
                self.bandListening = true
                self.state = .recording
                self.setIcon("mic.fill")
                self.overlay.show("🎙  Wristband: listening… release, then press Send")
            case .send:
                // Bouton Envoyer : envoie la transcription en attente, sinon signale qu'il n'y a rien.
                if self.state == .pending { self.sendWork?.cancel(); self.send(simulate: false) }
                else { self.band.haptic(.error) }
            case .approve: self.runAction("approve")
            case .denyOrStop:
                if self.state == .pending { self.cancel() } else { self.runAction("deny-or-stop") }
            default: break
            }
        }
        band.onAudio = { [weak self] url in
            guard let self = self, self.bandListening else { try? FileManager.default.removeItem(at: url); return }
            self.bandListening = false
            self.handleAudio(url, simulate: false, fromBand: true)
        }
    }

    /// Octet d'état envoyé au bracelet (LED) : 0 prompt, 1 travaille, 2 permission, 3 aucune session.
    private func bandStateByte(_ s: SessionInfo?) -> UInt8 {
        switch s?.state {
        case "idle": return 0
        case "working": return 1
        case "permission": return 2
        default: return 3
        }
    }

    private func pollSessions() {
        let sessions = readSessions()
        let signature = sessions.map { "\($0.id)\($0.state)\($0.pending ?? "")" }.joined(separator: "|")
        if signature != menuSignature {
            menuSignature = signature
            rebuildMenu(sessions)
        }
        if state == .idle { setIcon(restingIcon(sessions)) }
        let stateByte = bandStateByte(sessions.first)
        if stateByte != lastBandState {
            lastBandState = stateByte
            band.sendState(stateByte)
        }

        for s in sessions {
            let previous = known[s.id]
            known[s.id] = s.state
            guard previous != nil, previous != s.state else { continue }
            if s.state == "permission" {
                NSSound(named: "Glass")?.play()
                band.haptic(.permission)
                announce(s)
                permissionShown = s.id
                overlay.show("⚠️  \(s.folder) — the agent asks:\n\(s.pending ?? "an action")\n\n⌃⌥↩ approve · ⌃⌥⌫ deny")
            } else if previous == "working" && s.state == "idle" {
                NSSound(named: "Hero")?.play()
                band.haptic(.done)
                overlay.show("✓  \(s.folder) — Claude a fini", hideAfter: 2.5)
            }
            if previous == "permission" && s.state != "permission" && permissionShown == s.id {
                permissionShown = nil
                if s.state != "idle" { overlay.show("Permission handled", hideAfter: 1.2) }
            }
        }
        let alive = Set(sessions.map { $0.id })
        known = known.filter { alive.contains($0.key) }
    }

    /// Boutons du bracelet (simulés au clavier) : approve, ou refuser / arrêter selon l'état.
    private func runAction(_ action: String) {
        let current = readSessions().first
        var cmd = action
        if action == "deny-or-stop" { cmd = current?.state == "permission" ? "deny" : "stop" }
        DispatchQueue.global(qos: .userInitiated).async {
            let r = runCLI([cmd])
            let msg = r.output.trimmingCharacters(in: .whitespacesAndNewlines)
                .replacingOccurrences(of: "awaytap: ", with: "").replacingOccurrences(of: "awaytap: ", with: "")
            DispatchQueue.main.async {
                let labels = ["approve": "✓ Approved", "deny": "✗ Denied", "stop": "■ Agent stopped"]
                self.overlay.show(r.code == 0 ? (labels[cmd] ?? cmd) : "✗ \(msg)", hideAfter: 1.8)
                self.band.haptic(r.code == 0 ? .tick : .error)
            }
        }
    }

    private func onDictateKey(pressed: Bool) {
        switch (state, pressed) {
        case (.idle, true): startRecording()
        case (.recording, false): stopRecording()
        case (.pending, true): cancel()
        default: break
        }
    }

    private func startRecording() {
        guard AVCaptureDevice.authorizationStatus(for: .audio) == .authorized else {
            overlay.show("Allow the microphone: System Settings › Privacy › Microphone › Awaytap", hideAfter: 4)
            AVCaptureDevice.requestAccess(for: .audio) { _ in }
            return
        }
        guard recorder.start() else {
            overlay.show("Couldn’t open the microphone", hideAfter: 3)
            return
        }
        state = .recording
        setIcon("mic.fill")
        overlay.show("🎙  Listening… release to send")
    }

    private func stopRecording() {
        guard let url = recorder.stop() else { state = .idle; return }
        handleAudio(url, simulate: false)
    }

    private func handleAudio(_ url: URL, simulate: Bool, fromBand: Bool = false) {
        state = .transcribing
        setIcon("waveform")
        overlay.show("Transcription…")
        DispatchQueue.global(qos: .userInitiated).async {
            let result = runCLI(["transcribe", url.path])
            if !simulate { try? FileManager.default.removeItem(at: url) }  // l'audio n'est jamais conservé
            let json = (try? JSONSerialization.jsonObject(with: Data(result.output.utf8))) as? [String: Any]
            DispatchQueue.main.async {
                guard result.code == 0, let text = json?["text"] as? String else {
                    let err = json?["error"] as? String ?? "Transcription failed"
                    self.finish("✗ \(err)", exit: simulate)
                    return
                }
                if text.isEmpty { self.finish("Nothing heard", exit: simulate); return }
                self.propose(text, simulate: simulate, waitForSend: fromBand)
            }
        }
    }

    /// Dictée au clavier : envoi automatique après `sendDelay`. Dictée au bracelet : on attend
    /// le bouton Envoyer (relire avant d'envoyer), et on abandonne au bout de `bandSendTimeout`.
    private func propose(_ text: String, simulate: Bool, waitForSend: Bool = false) {
        state = .pending
        pendingText = text
        print("awaytap-hub: transcrit « \(text) »")
        HotKeys.register(id: cancelKey, keyCode: kVK_Escape, modifiers: 0) { [weak self] pressed in
            if pressed { self?.cancel() }
        }
        if waitForSend {
            overlay.show("→ \(text)\n\nPress Send on the wristband · hold the mic to redo")
            band.haptic(.tick)
            let expire = DispatchWorkItem { [weak self] in self?.cancel() }
            sendWork = expire
            DispatchQueue.main.asyncAfter(deadline: .now() + bandSendTimeout, execute: expire)
            return
        }
        overlay.show("→ \(text)\n\nSending in 2 s · Esc to cancel")
        let work = DispatchWorkItem { [weak self] in self?.send(simulate: simulate) }
        sendWork = work
        DispatchQueue.main.asyncAfter(deadline: .now() + sendDelay, execute: work)
    }

    private func cancel() {
        sendWork?.cancel()
        HotKeys.unregister(id: cancelKey)
        finish("Cancelled", exit: false)
    }

    private func send(simulate: Bool) {
        HotKeys.unregister(id: cancelKey)
        let text = pendingText
        DispatchQueue.global(qos: .userInitiated).async {
            let result = runCLI(["send", text])
            DispatchQueue.main.async {
                if result.code == 0 {
                    self.finish("✓ Sent to the session", exit: simulate)
                } else {
                    let err = result.output.trimmingCharacters(in: .whitespacesAndNewlines)
                        .replacingOccurrences(of: "awaytap: ", with: "").replacingOccurrences(of: "awaytap: ", with: "")
                    self.finish("✗ \(err)", exit: simulate)
                }
            }
        }
    }

    private func finish(_ message: String, exit: Bool) {
        state = .idle
        setIcon(restingIcon(readSessions()))
        overlay.show(message, hideAfter: 1.8)
        if message.hasPrefix("✓") { band.haptic(.tick) }
        else if message.hasPrefix("✗") || message == "Nothing heard" { band.haptic(.error) }
        print("awaytap-hub: \(message)")
        if exit { DispatchQueue.main.asyncAfter(deadline: .now() + 2) { NSApp.terminate(nil) } }
    }
}

// Mode test sans bracelet : --decode-packets ENTRÉE SORTIE.wav
// ENTRÉE = suite de [longueur u16 LE][paquet], comme reçus en BLE (voir adpcm.py).
let cliArgs = CommandLine.arguments
if let i = cliArgs.firstIndex(of: "--decode-packets"), i + 2 < cliArgs.count {
    let raw = [UInt8]((try? Data(contentsOf: URL(fileURLWithPath: cliArgs[i + 1]))) ?? Data())
    var packets: [Data] = []
    var pos = 0
    while pos + 2 <= raw.count {
        let len = Int(raw[pos]) | (Int(raw[pos + 1]) << 8)
        guard pos + 2 + len <= raw.count else { break }
        packets.append(Data(raw[(pos + 2)..<(pos + 2 + len)]))
        pos += 2 + len
    }
    let samples = ADPCM.decode(packets)
    do {
        try ADPCM.wav(samples).write(to: URL(fileURLWithPath: cliArgs[i + 2]))
        print("décodé : \(packets.count) paquets → \(samples.count) échantillons")
        exit(0)
    } catch {
        print("erreur : \(error)")
        exit(1)
    }
}

let app = NSApplication.shared
let hub = AwaytapHub()
app.delegate = hub
app.setActivationPolicy(.accessory)
app.run()
