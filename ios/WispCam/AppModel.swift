import AVFoundation
import Darwin
import SwiftUI
import UIKit

enum Quality: String, CaseIterable, Identifiable {
    case hd720 = "720p"
    case hd1080 = "1080p"

    var id: String { rawValue }
    var preset: AVCaptureSession.Preset { self == .hd720 ? .hd1280x720 : .hd1920x1080 }
    var bitrate: Int { self == .hd720 ? 4_000_000 : 8_000_000 }
}

enum Permission {
    case unknown, granted, denied
}

final class AppModel: ObservableObject {
    @Published var permission: Permission = .unknown
    @Published var link = LinkServer.Status(state: .starting, computer: nil, viaUSB: false)
    @Published var stats = ""
    @Published var cameras: [CameraOption] = []
    @Published var cameraID = "" {
        didSet {
            guard cameraID != oldValue else { return }
            defaults.set(cameraID, forKey: "camera")
            reconfigure()
        }
    }
    @Published var quality: Quality = .hd1080 {
        didSet {
            guard quality != oldValue else { return }
            defaults.set(quality.rawValue, forKey: "quality")
            reconfigure()
        }
    }
    @Published var micOn = true {
        didSet {
            guard micOn != oldValue else { return }
            defaults.set(micOn, forKey: "mic")
            if micOn { withMicPermission { self.reconfigure() } } else { reconfigure() }
        }
    }
    @Published var torchOn = false {
        didSet { if torchOn != oldValue { camera.setTorch(torchOn) } }
    }
    @Published var torchAvailable = false
    @Published var dimmed = false {
        didSet { if dimmed != oldValue { applyDim() } }
    }
    @Published var scanning = false
    @Published var scanHint: String?
    @Published var notice: String?
    @Published var addresses: [String] = []
    @Published var zoom: CGFloat = 1
    @Published var trustedCount = 0

    let camera = CameraController()
    private let encoder = VideoEncoder()
    private let server = LinkServer()
    private let defaults = UserDefaults.standard
    private var started = false
    private var statsTimer: Timer?
    private var savedBrightness: CGFloat?
    private var pinchStartZoom: CGFloat?
    private var switchedCameraForScan = false
    private var noticeTimer: Timer?

    init() {
        // Property observers don't run here.
        cameraID = defaults.string(forKey: "camera") ?? ""
        quality = Quality(rawValue: defaults.string(forKey: "quality") ?? "") ?? .hd1080
        micOn = defaults.object(forKey: "mic") as? Bool ?? true
        trustedCount = TrustStore.shared.count
        wire()
    }

    private func wire() {
        let encoder = self.encoder
        let server = self.server
        server.deviceName = UIDevice.current.name
        server.pairedComputers = { TrustStore.shared.all }

        camera.onVideoFrame = { buffer, time in
            // Frames the network can't take right now are skipped before encoding,
            // so the encoder's picture chain stays intact and nothing queues up.
            guard server.isStreaming, !server.isCongested else { return }
            encoder.encode(buffer, time: time)
        }
        camera.onAudio = { pcm, time in
            guard server.isStreaming else { return }
            server.sendAudio(pcm, micros: Self.micros(time))
        }
        encoder.onAccessUnit = { data, keyframe, time in
            server.sendVideo(data, keyframe: keyframe, micros: Self.micros(time))
        }
        server.onKeyframeRequest = { encoder.requestKeyframe() }
        let camera = self.camera
        server.onSessionStart = { wanted in
            let frameRate = camera.setFrameRate(wanted)
            encoder.frameRate = frameRate
            encoder.restart()
            return frameRate
        }
        server.onStatus = { [weak self] status in
            guard let self else { return }
            let wasStreaming = self.link.state == .streaming
            self.link = status
            if status.state == .streaming, !wasStreaming {
                encoder.bitrate = self.quality.bitrate
            }
            if status.state != .streaming { self.stats = "" }
            self.trustedCount = TrustStore.shared.count
        }
        camera.onCode = { [weak self] code in self?.scanned(code) }
        camera.onTorchAvailable = { [weak self] available in
            self?.torchAvailable = available
            if !available { self?.torchOn = false }
        }
    }

    private static func micros(_ time: CMTime) -> UInt64 {
        let seconds = CMTimeGetSeconds(time)
        return seconds.isFinite && seconds > 0 ? UInt64(seconds * 1_000_000) : 0
    }

    // MARK: Lifecycle

    func start() {
        guard !started else { return }
        started = true
        #if targetEnvironment(simulator)
        permission = .granted
        begin()
        #else
        switch AVCaptureDevice.authorizationStatus(for: .video) {
        case .authorized:
            permission = .granted
            begin()
        case .notDetermined:
            AVCaptureDevice.requestAccess(for: .video) { granted in
                DispatchQueue.main.async {
                    self.permission = granted ? .granted : .denied
                    if granted { self.begin() }
                }
            }
        default:
            permission = .denied
        }
        #endif
    }

    private func begin() {
        cameras = CameraController.availableCameras()
        if !cameras.contains(where: { $0.id == cameraID }) {
            cameraID = CameraController.defaultCameraID() ?? cameras.first?.id ?? ""
        }
        if micOn { withMicPermission { self.reconfigure() } } else { reconfigure() }
        camera.start()
        server.start()
        UIApplication.shared.isIdleTimerDisabled = true
        addresses = Self.wifiAddresses()
        statsTimer = Timer.scheduledTimer(withTimeInterval: 1, repeats: true) { [weak self] _ in self?.tick() }
    }

    func scenePhaseChanged(_ phase: ScenePhase) {
        switch phase {
        case .active:
            guard started, permission == .granted else { return }
            camera.start()
            server.start()
            UIApplication.shared.isIdleTimerDisabled = true
            addresses = Self.wifiAddresses()
        case .inactive, .background:
            if dimmed { dimmed = false }
            stopPairing()
        @unknown default:
            break
        }
    }

    private func withMicPermission(_ then: @escaping () -> Void) {
        #if targetEnvironment(simulator)
        then()
        #else
        switch AVCaptureDevice.authorizationStatus(for: .audio) {
        case .authorized:
            then()
        case .notDetermined:
            AVCaptureDevice.requestAccess(for: .audio) { granted in
                DispatchQueue.main.async {
                    if !granted { self.micOn = false }
                    then()
                }
            }
        default:
            micOn = false
            then()
        }
        #endif
    }

    private func reconfigure() {
        guard started, permission == .granted, !cameraID.isEmpty else { return }
        camera.configure(cameraID: cameraID, preset: quality.preset, audio: micOn)
        encoder.bitrate = quality.bitrate
        zoom = 1
        torchOn = false
    }

    private func tick() {
        let counters = server.takeCounters()
        guard link.state == .streaming else { return }
        let size = encoder.currentSize
        var parts: [String] = []
        if size.width > 0 { parts.append("\(size.width)×\(size.height)") }
        parts.append("\(counters.frames) fps")
        parts.append(String(format: "%.1f Mbps", Double(counters.bytes) * 8 / 1_000_000))
        stats = parts.joined(separator: " · ")
    }

    // MARK: Controls

    func focus(at point: CGPoint) {
        camera.focus(atLayerPoint: point)
    }

    func pinch(scale: CGFloat, ended: Bool) {
        if pinchStartZoom == nil { pinchStartZoom = zoom }
        let target = max(1, min((pinchStartZoom ?? 1) * scale, camera.maxZoom))
        zoom = target
        camera.setZoom(target)
        if ended { pinchStartZoom = nil }
    }

    func forgetComputers() {
        TrustStore.shared.forgetAll()
        trustedCount = 0
        server.reload()
    }

    // MARK: Pairing

    func startPairing() {
        guard started, permission == .granted, !scanning else { return }
        scanning = true
        scanHint = nil
        dimmed = false
        // Scan with a back camera even when the front one is selected.
        if camera.isUsingFrontCamera, let back = CameraController.defaultCameraID() {
            switchedCameraForScan = true
            camera.configure(cameraID: back, preset: quality.preset, audio: micOn)
        }
        camera.startScanning()
    }

    func stopPairing() {
        guard scanning else { return }
        scanning = false
        camera.stopScanning()
        if switchedCameraForScan {
            switchedCameraForScan = false
            reconfigure()
        }
    }

    private func scanned(_ code: String) {
        guard scanning else { return }
        guard let computer = PairedComputer(pairingCode: code) else {
            scanHint = "That isn’t a WispCam pairing code. Scan the one WispCam shows on your computer."
            return
        }
        TrustStore.shared.add(computer)
        trustedCount = TrustStore.shared.count
        stopPairing()
        server.reload()
        UINotificationFeedbackGenerator().notificationOccurred(.success)
        show(notice: "Paired with \(computer.name)")
    }

    private func show(notice text: String) {
        notice = text
        noticeTimer?.invalidate()
        noticeTimer = Timer.scheduledTimer(withTimeInterval: 4, repeats: false) { [weak self] _ in self?.notice = nil }
    }

    private func applyDim() {
        let screen = UIScreen.main
        if dimmed {
            savedBrightness = screen.brightness
            screen.brightness = 0
        } else if let brightness = savedBrightness {
            screen.brightness = brightness
            savedBrightness = nil
        }
    }

    /// This phone's addresses on Wi-Fi, to show for connecting by hand.
    static func wifiAddresses() -> [String] {
        var result: [String] = []
        var list: UnsafeMutablePointer<ifaddrs>?
        guard getifaddrs(&list) == 0, let first = list else { return [] }
        defer { freeifaddrs(list) }
        for pointer in sequence(first: first, next: { $0.pointee.ifa_next }) {
            let entry = pointer.pointee
            guard let address = entry.ifa_addr, address.pointee.sa_family == UInt8(AF_INET),
                  String(cString: entry.ifa_name).hasPrefix("en") else { continue }
            var host = [CChar](repeating: 0, count: Int(NI_MAXHOST))
            if getnameinfo(address, socklen_t(address.pointee.sa_len), &host, socklen_t(host.count), nil, 0, NI_NUMERICHOST) == 0 {
                result.append(String(cString: host))
            }
        }
        return result
    }
}
