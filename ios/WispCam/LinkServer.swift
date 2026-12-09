import Foundation
import Network
import Security

/// Listens for the `wispcam` program on a computer and streams to it.
///
/// The phone is the server, like DroidCam: it advertises `_wispcam._tcp` with
/// Bonjour and accepts connections on port 4848, which also arrive through a
/// USB cable when the computer connects via usbmuxd. Every connection is TLS
/// with the key from the computer's pairing code (pre-shared key plus
/// ephemeral ECDH), so only paired computers can connect and nobody on the
/// network can watch or change the stream. With nothing paired it doesn't
/// listen at all. See PROTOCOL.md.
final class LinkServer {
    enum State: Equatable {
        case starting, unpaired, waiting, streaming
        case failed(String)
    }

    struct Status: Equatable {
        var state: State
        var computer: String?
        var viaUSB: Bool
    }

    static let port: UInt16 = 4848
    static let serviceType = "_wispcam._tcp"
    static let protocolVersion = 2
    /// TLS_ECDHE_PSK_WITH_CHACHA20_POLY1305_SHA256: the only suite allowed.
    static let cipherSuite: UInt16 = 0xCCAC

    enum MessageType: UInt8 {
        case hello = 0x01
        case keyframeRequest = 0x02
        case welcome = 0x81
        case video = 0x82
        case audio = 0x83
        case reject = 0x8F
    }

    /// Called on the main queue.
    var onStatus: ((Status) -> Void)?
    /// The computers allowed to connect; read whenever the listener starts.
    var pairedComputers: () -> [PairedComputer] = { [] }
    /// Called on any queue.
    var onKeyframeRequest: (() -> Void)?
    /// Called on any queue when a computer connects (or takes over from another),
    /// with the frame rate it asked for. Returns the rate the camera will run at.
    var onSessionStart: ((Int) -> Int)?
    /// Shown to the computer.
    var deviceName = "iPhone"

    private let queue = DispatchQueue(label: "wispcam.link")
    private var listener: NWListener?
    private var active: Session?
    private var computers: [PairedComputer] = []

    // Shared with the capture and encoder threads.
    private let lock = NSLock()
    private var streaming = false
    private var inFlight = 0
    private var bytesSent = 0
    private var framesSent = 0

    /// Above this many queued bytes new video frames are skipped (not encoded), so a
    /// slow network adds no delay. About a quarter of a second at 1080p.
    private let videoQueueLimit = 700_000
    private let audioQueueLimit = 2_000_000

    var isStreaming: Bool { lock.withLock { streaming } }
    var isCongested: Bool { lock.withLock { inFlight > videoQueueLimit } }

    func takeCounters() -> (bytes: Int, frames: Int) {
        lock.withLock {
            defer { bytesSent = 0; framesSent = 0 }
            return (bytesSent, framesSent)
        }
    }

    // MARK: Listening

    func start() {
        queue.async { self.startListener() }
    }

    /// Call after pairing or forgetting computers: listens again with the new keys.
    func reload() {
        queue.async {
            if let old = self.listener {
                self.listener = nil
                old.cancel()
            }
            let ids = Set(self.pairedComputers().map(\.id))
            if let session = self.active, !ids.contains(session.computerID) {
                session.connection.cancel()
            }
            self.startListener()
        }
    }

    private func startListener() {
        guard listener == nil else { return }
        computers = pairedComputers()
        guard !computers.isEmpty else {
            // Nothing could complete the handshake: don't listen or advertise at all.
            if active == nil { report(.unpaired) }
            return
        }
        let tcp = NWProtocolTCP.Options()
        tcp.noDelay = true
        let parameters = NWParameters(tls: Self.tlsOptions(for: computers), tcp: tcp)
        parameters.allowLocalEndpointReuse = true
        guard let port = NWEndpoint.Port(rawValue: Self.port),
              let newListener = try? NWListener(using: parameters, on: port) else {
            report(.failed("Couldn't open port \(Self.port)"))
            retryListener()
            return
        }
        newListener.service = NWListener.Service(type: Self.serviceType)
        newListener.newConnectionHandler = { [weak self] connection in self?.accept(connection) }
        newListener.stateUpdateHandler = { [weak self, weak newListener] state in
            guard let self else { return }
            switch state {
            case .ready:
                if self.active == nil { self.report(.waiting) }
            case .failed(let error):
                self.report(.failed("Network error: \(error.localizedDescription)"))
                newListener?.cancel()
                if self.listener === newListener { self.listener = nil }
                self.retryListener()
            case .cancelled:
                if self.listener === newListener { self.listener = nil }
            default:
                break
            }
        }
        listener = newListener
        newListener.start(queue: queue)
    }

    private func retryListener() {
        queue.asyncAfter(deadline: .now() + 2) { [weak self] in self?.startListener() }
    }

    /// TLS 1.2 with one pre-shared key per paired computer (its id is the PSK
    /// identity) and only the ECDHE-PSK ChaCha20-Poly1305 suite. Apple's TLS
    /// doesn't offer external pre-shared keys with TLS 1.3.
    private static func tlsOptions(for computers: [PairedComputer]) -> NWProtocolTLS.Options {
        let tls = NWProtocolTLS.Options()
        let options = tls.securityProtocolOptions
        for computer in computers {
            sec_protocol_options_add_pre_shared_key(options, dispatchData(computer.key), dispatchData(Data(computer.id.utf8)))
        }
        sec_protocol_options_append_tls_ciphersuite(options, tls_ciphersuite_t(rawValue: cipherSuite)!)
        sec_protocol_options_set_min_tls_protocol_version(options, .TLSv12)
        sec_protocol_options_set_max_tls_protocol_version(options, .TLSv12)
        return tls
    }

    private static func dispatchData(_ data: Data) -> __DispatchData {
        data.withUnsafeBytes { DispatchData(bytes: $0) } as __DispatchData
    }

    // MARK: Connections

    private final class Session {
        let connection: NWConnection
        var name = "Computer"
        var computerID = ""
        var viaUSB = false
        var authenticated = false
        var frameRate = 30  // what the computer asked for

        init(_ connection: NWConnection) { self.connection = connection }
    }

    private func accept(_ connection: NWConnection) {
        let session = Session(connection)
        // The handler keeps the session alive until the connection ends, then lets go.
        connection.stateUpdateHandler = { [weak self] state in
            guard let self else { return }
            switch state {
            case .ready:
                // The TLS handshake succeeded, so the computer holds a paired key.
                guard Self.usesExpectedCipher(connection) else { connection.cancel(); return }
                self.readMessage(session)
            case .failed:
                connection.cancel()
            case .cancelled:
                connection.stateUpdateHandler = nil
                self.ended(session)
            default:
                break
            }
        }
        connection.start(queue: queue)
        // Drop connections that don't finish the handshake and introduce themselves.
        queue.asyncAfter(deadline: .now() + 10) { [weak session] in
            if let session, !session.authenticated { session.connection.cancel() }
        }
    }

    private static func usesExpectedCipher(_ connection: NWConnection) -> Bool {
        guard let metadata = connection.metadata(definition: NWProtocolTLS.definition) as? NWProtocolTLS.Metadata else {
            return false
        }
        let suite = sec_protocol_metadata_get_negotiated_tls_ciphersuite(metadata.securityProtocolMetadata)
        return suite.rawValue == cipherSuite
    }

    private func readMessage(_ session: Session) {
        session.connection.receive(minimumIncompleteLength: 5, maximumLength: 5) { [weak self] data, _, _, error in
            guard let self else { return }
            guard error == nil, let data, data.count == 5 else { session.connection.cancel(); return }
            let header = [UInt8](data)
            let length = Int(header[1]) << 24 | Int(header[2]) << 16 | Int(header[3]) << 8 | Int(header[4])
            guard length <= 65_536 else { session.connection.cancel(); return }
            if length == 0 {
                self.handle(session, header[0], Data())
                self.readMessage(session)
                return
            }
            session.connection.receive(minimumIncompleteLength: length, maximumLength: length) { [weak self] body, _, _, error in
                guard let self else { return }
                guard error == nil, let body, body.count == length else { session.connection.cancel(); return }
                self.handle(session, header[0], body)
                self.readMessage(session)
            }
        }
    }

    private func handle(_ session: Session, _ type: UInt8, _ body: Data) {
        switch MessageType(rawValue: type) {
        case .hello:
            hello(session, body)
        case .keyframeRequest:
            if session.authenticated { onKeyframeRequest?() }
        default:
            break
        }
    }

    private struct Hello: Decodable {
        let proto: Int
        let id: String
        let transport: String?
        let fps: Int?  // absent from computers older than the frame-rate setting
    }

    private func hello(_ session: Session, _ body: Data) {
        guard !session.authenticated,
              let hello = try? JSONDecoder().decode(Hello.self, from: body) else {
            reject(session, "Bad hello")
            return
        }
        guard hello.proto == Self.protocolVersion else {
            reject(session, "The phone app and the computer program are different versions: update both")
            return
        }
        // Only paired computers get through the handshake; the id picks the name to show.
        guard let computer = computers.first(where: { $0.id == hello.id }) else {
            reject(session, "This computer isn't paired with the phone")
            return
        }
        session.name = computer.name
        session.computerID = computer.id
        session.viaUSB = hello.transport == "usb"
        session.frameRate = min(max(hello.fps ?? 30, 1), 60)
        activate(session)
    }

    private func activate(_ session: Session) {
        guard session.connection.state == .ready else {
            if active == nil { report(.waiting) }
            return
        }
        let previous = active
        active = session
        session.authenticated = true
        previous?.connection.cancel()
        lock.withLock { streaming = true }
        let frameRate = onSessionStart?(session.frameRate) ?? 30

        let welcome: [String: Any] = [
            "proto": Self.protocolVersion,
            "device": deviceName,
            "app": Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? "",
            "codec": "h264",
            "fps": frameRate,
            "audio": ["rate": 48_000, "channels": 1, "format": "s16le"],
        ]
        let body = (try? JSONSerialization.data(withJSONObject: welcome)) ?? Data()
        session.connection.send(content: Self.frame(.welcome, body), completion: .contentProcessed { _ in })
        report(.streaming, computer: session.name, viaUSB: session.viaUSB)
    }

    private func ended(_ session: Session) {
        guard active === session else { return }
        active = nil
        lock.withLock { streaming = false }
        report(listener == nil && computers.isEmpty ? .unpaired : .waiting)
    }

    /// `retry`: seconds after which trying again makes sense, if soon.
    private func reject(_ session: Session, _ reason: String, retry: Int? = nil) {
        var message: [String: Any] = ["reason": reason]
        if let retry { message["retry"] = retry }
        let body = (try? JSONSerialization.data(withJSONObject: message)) ?? Data()
        session.connection.send(content: Self.frame(.reject, body), completion: .contentProcessed { _ in
            session.connection.cancel()
        })
    }

    // MARK: Sending (any thread)

    func sendVideo(_ accessUnit: Data, keyframe: Bool, micros: UInt64) {
        var payload = Data(capacity: accessUnit.count + 9)
        Self.append(&payload, micros)
        payload.append(keyframe ? 1 : 0)
        payload.append(accessUnit)
        enqueue(.video, payload, isFrame: true)
    }

    func sendAudio(_ pcm: Data, micros: UInt64) {
        if lock.withLock({ inFlight > audioQueueLimit }) { return }
        var payload = Data(capacity: pcm.count + 8)
        Self.append(&payload, micros)
        payload.append(pcm)
        enqueue(.audio, payload, isFrame: false)
    }

    private func enqueue(_ type: MessageType, _ payload: Data, isFrame: Bool) {
        let data = Self.frame(type, payload)
        let size = data.count
        lock.withLock { inFlight += size }
        queue.async {
            guard let session = self.active, session.authenticated else {
                self.lock.withLock { self.inFlight = max(0, self.inFlight - size) }
                return
            }
            session.connection.send(content: data, completion: .contentProcessed { [weak self] error in
                guard let self else { return }
                self.lock.withLock {
                    self.inFlight = max(0, self.inFlight - size)
                    if error == nil {
                        self.bytesSent += size
                        if isFrame { self.framesSent += 1 }
                    }
                }
            })
        }
    }

    private static func frame(_ type: MessageType, _ payload: Data) -> Data {
        var data = Data(capacity: payload.count + 5)
        data.append(type.rawValue)
        let length = UInt32(payload.count)
        data.append(contentsOf: [UInt8(length >> 24), UInt8(length >> 16 & 0xFF), UInt8(length >> 8 & 0xFF), UInt8(length & 0xFF)])
        data.append(payload)
        return data
    }

    private static func append(_ data: inout Data, _ value: UInt64) {
        for shift in stride(from: 56, through: 0, by: -8) {
            data.append(UInt8(value >> UInt64(shift) & 0xFF))
        }
    }

    private func report(_ state: State, computer: String? = nil, viaUSB: Bool = false) {
        let status = Status(state: state, computer: computer, viaUSB: viaUSB)
        DispatchQueue.main.async { self.onStatus?(status) }
    }
}

/// A computer this phone may stream to, from its pairing code.
struct PairedComputer: Codable, Equatable {
    let id: String
    var name: String
    var key: Data

    /// Reads the code `wispcam --pair` shows: wispcam://pair?v=2&id=<uuid>&k=<32 bytes, base64url>&n=<name>
    init?(pairingCode: String) {
        guard pairingCode.count < 512,
              let url = URLComponents(string: pairingCode),
              url.scheme == "wispcam", url.host == "pair" else { return nil }
        var values: [String: String] = [:]
        for item in url.queryItems ?? [] { values[item.name] = item.value }
        guard values["v"] == String(LinkServer.protocolVersion),
              let id = values["id"], UUID(uuidString: id) != nil, id.count == 36,
              let encodedKey = values["k"], let key = Data(base64URLEncoded: encodedKey), key.count == 32 else { return nil }
        let name = (values["n"] ?? "")
            .unicodeScalars.filter { !CharacterSet.controlCharacters.contains($0) }
            .map(String.init).joined()
            .trimmingCharacters(in: .whitespaces)
        self.id = id
        self.name = name.isEmpty ? "Computer" : String(name.prefix(64))
        self.key = key
    }
}

extension Data {
    init?(base64URLEncoded text: String) {
        var base64 = text.replacingOccurrences(of: "-", with: "+").replacingOccurrences(of: "_", with: "/")
        base64 += String(repeating: "=", count: (4 - base64.count % 4) % 4)
        self.init(base64Encoded: base64)
    }
}

/// Paired computers and their keys, kept in the Keychain on this device only
/// (not backed up to other devices, not synced).
final class TrustStore {
    static let shared = TrustStore()

    private let lock = NSLock()
    private var computers: [PairedComputer] = []
    private let query: [String: Any] = [
        kSecClass as String: kSecClassGenericPassword,
        kSecAttrService as String: "com.fishersghoststudios.wispcam.paired",
        kSecAttrAccount as String: "computers",
    ]

    private init() {
        let defaults = UserDefaults.standard
        // Keychain items outlive the app: start empty after a reinstall.
        if !defaults.bool(forKey: "pairingStoreReady") {
            SecItemDelete(query as CFDictionary)
            defaults.removeObject(forKey: "trustedComputers")  // version 1's trust list (no longer used)
            defaults.set(true, forKey: "pairingStoreReady")
        }
        computers = load()
    }

    var all: [PairedComputer] { lock.withLock { computers } }
    var count: Int { lock.withLock { computers.count } }

    func add(_ computer: PairedComputer) {
        lock.withLock {
            computers.removeAll { $0.id == computer.id }
            computers.append(computer)
            save()
        }
    }

    func forgetAll() {
        lock.withLock {
            computers = []
            SecItemDelete(query as CFDictionary)
        }
    }

    private func load() -> [PairedComputer] {
        var search = query
        search[kSecReturnData as String] = true
        search[kSecMatchLimit as String] = kSecMatchLimitOne
        var result: AnyObject?
        guard SecItemCopyMatching(search as CFDictionary, &result) == errSecSuccess, let data = result as? Data else { return [] }
        return (try? JSONDecoder().decode([PairedComputer].self, from: data)) ?? []
    }

    private func save() {
        guard let data = try? JSONEncoder().encode(computers) else { return }
        let update: [String: Any] = [kSecValueData as String: data]
        if SecItemUpdate(query as CFDictionary, update as CFDictionary) == errSecItemNotFound {
            var item = query
            item[kSecValueData as String] = data
            item[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
            SecItemAdd(item as CFDictionary, nil)
        }
    }
}
