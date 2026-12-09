import AVFoundation
import UIKit

struct CameraOption: Identifiable, Hashable {
    let id: String
    let name: String
}

/// Owns the capture session: picks the lens and resolution, keeps the picture
/// upright, and hands out video frames and 48 kHz mono microphone sound.
final class CameraController: NSObject {
    let session = AVCaptureSession()
    let previewLayer: AVCaptureVideoPreviewLayer

    /// Called on the video queue.
    var onVideoFrame: ((CVPixelBuffer, CMTime) -> Void)?
    /// 16-bit mono PCM at 48 kHz; called on the audio queue.
    var onAudio: ((Data, CMTime) -> Void)?
    /// Called on the main queue.
    var onTorchAvailable: ((Bool) -> Void)?
    /// QR codes seen while scanning; called on the main queue.
    var onCode: ((String) -> Void)?

    private let sessionQueue = DispatchQueue(label: "wispcam.session")
    private let videoQueue = DispatchQueue(label: "wispcam.video", qos: .userInteractive)
    private let audioQueue = DispatchQueue(label: "wispcam.audio", qos: .userInteractive)
    private let videoOutput = AVCaptureVideoDataOutput()
    private let audioOutput = AVCaptureAudioDataOutput()
    private let codeOutput = AVCaptureMetadataOutput()
    private let audioPacker = AudioPacker()
    private var videoInput: AVCaptureDeviceInput?
    private var audioInput: AVCaptureDeviceInput?
    // Used on the session queue.
    private var currentPreset: AVCaptureSession.Preset = .hd1920x1080
    private var wantedFrameRate = 30
    private var rotationCoordinator: AVCaptureDevice.RotationCoordinator?
    private var rotationObservations: [NSKeyValueObservation] = []
    #if targetEnvironment(simulator)
    private let testPattern = TestPattern()
    #endif

    override init() {
        previewLayer = AVCaptureVideoPreviewLayer(session: session)
        previewLayer.videoGravity = .resizeAspect
        super.init()
        // The camera stays in plain HD colour (see pinColorSpace), never P3.
        session.automaticallyConfiguresCaptureDeviceForWideColor = false
        // E.g. after iOS resets its media services: start the camera again.
        NotificationCenter.default.addObserver(
            forName: AVCaptureSession.runtimeErrorNotification, object: session, queue: nil
        ) { [weak self] _ in
            self?.sessionQueue.asyncAfter(deadline: .now() + 0.5) {
                guard let self, !self.session.isRunning else { return }
                self.session.startRunning()
            }
        }
    }

    // MARK: Cameras

    static func availableCameras() -> [CameraOption] {
        #if targetEnvironment(simulator)
        return [CameraOption(id: "test", name: "Test pattern")]
        #else
        let types: [AVCaptureDevice.DeviceType] = [.builtInWideAngleCamera, .builtInUltraWideCamera, .builtInTelephotoCamera]
        let devices = AVCaptureDevice.DiscoverySession(deviceTypes: types, mediaType: .video, position: .unspecified).devices
        func rank(_ d: AVCaptureDevice) -> Int {
            let side = d.position == .front ? 10 : 0
            switch d.deviceType {
            case .builtInWideAngleCamera: return side
            case .builtInUltraWideCamera: return side + 1
            default: return side + 2
            }
        }
        return devices.sorted { rank($0) < rank($1) }.map { CameraOption(id: $0.uniqueID, name: label(for: $0)) }
        #endif
    }

    static func defaultCameraID() -> String? {
        #if targetEnvironment(simulator)
        return "test"
        #else
        return AVCaptureDevice.default(.builtInWideAngleCamera, for: .video, position: .back)?.uniqueID
            ?? AVCaptureDevice.default(for: .video)?.uniqueID
        #endif
    }

    private static func label(for device: AVCaptureDevice) -> String {
        if device.position == .front { return "Front" }
        switch device.deviceType {
        case .builtInUltraWideCamera: return "Ultra wide"
        case .builtInTelephotoCamera: return "Telephoto"
        default: return "Back"
        }
    }

    // MARK: Session

    func configure(cameraID: String, preset: AVCaptureSession.Preset, audio: Bool) {
        sessionQueue.async { self.applyConfiguration(cameraID: cameraID, preset: preset, audio: audio) }
    }

    func start() {
        sessionQueue.async {
            #if targetEnvironment(simulator)
            self.testPattern.resume()
            #else
            if !self.session.isRunning { self.session.startRunning() }
            #endif
        }
    }

    private func applyConfiguration(cameraID: String, preset: AVCaptureSession.Preset, audio: Bool) {
        currentPreset = preset
        #if targetEnvironment(simulator)
        let size = preset == .hd1280x720 ? (1280, 720) : (1920, 1080)
        testPattern.start(width: size.0, height: size.1, fps: wantedFrameRate, audio: audio, queue: videoQueue,
                          onFrame: { [weak self] buffer, time in self?.onVideoFrame?(buffer, time) },
                          onAudio: { [weak self] data, time in self?.onAudio?(data, time) })
        #else
        session.beginConfiguration()

        let device = AVCaptureDevice(uniqueID: cameraID) ?? AVCaptureDevice.default(for: .video)
        if videoInput?.device != device {
            if let old = videoInput {
                session.removeInput(old)
                videoInput = nil
            }
            if let device, let input = try? AVCaptureDeviceInput(device: device), session.canAddInput(input) {
                session.addInput(input)
                videoInput = input
            }
        }
        session.sessionPreset = session.canSetSessionPreset(preset) ? preset : .high
        // Choosing a camera or a preset puts the frame rate back to 30.
        _ = applyFrameRate()

        if !session.outputs.contains(videoOutput) {
            videoOutput.videoSettings = [kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange]
            videoOutput.alwaysDiscardsLateVideoFrames = true
            videoOutput.setSampleBufferDelegate(self, queue: videoQueue)
            if session.canAddOutput(videoOutput) { session.addOutput(videoOutput) }
        }
        if let connection = videoOutput.connection(with: .video), connection.isVideoMirroringSupported {
            // Send the true picture; video-call apps mirror the self view themselves.
            connection.automaticallyAdjustsVideoMirroring = false
            connection.isVideoMirrored = false
        }

        if audio {
            if audioInput == nil, let mic = AVCaptureDevice.default(for: .audio),
               let input = try? AVCaptureDeviceInput(device: mic), session.canAddInput(input) {
                session.addInput(input)
                audioInput = input
            }
            if !session.outputs.contains(audioOutput) {
                audioOutput.setSampleBufferDelegate(self, queue: audioQueue)
                if session.canAddOutput(audioOutput) { session.addOutput(audioOutput) }
            }
        } else if let input = audioInput {
            session.removeInput(input)
            audioInput = nil
        }

        session.commitConfiguration()

        if let device {
            Self.pinColorSpace(device)
            DispatchQueue.main.async { self.followRotation(of: device) }
            let torch = device.hasTorch && device.isTorchModeSupported(.on)
            DispatchQueue.main.async { self.onTorchAvailable?(torch) }
        }
        #endif
    }

    // MARK: Frame rate

    /// Asks for this frame rate from now on (30 or 60). Returns the rate the camera
    /// will run at: 30 when it has no faster mode at the current size.
    func setFrameRate(_ fps: Int) -> Int {
        sessionQueue.sync {
            wantedFrameRate = fps
            #if targetEnvironment(simulator)
            return applyFrameRate()
            #else
            session.beginConfiguration()
            let frameRate = applyFrameRate()
            session.commitConfiguration()
            if let device = videoInput?.device { Self.pinColorSpace(device) }
            return frameRate
            #endif
        }
    }

    #if !targetEnvironment(simulator)
    /// Plain HD colour (BT.709), whatever the camera or format: what the encoder
    /// labels the stream as, and what apps on the computer expect.
    private static func pinColorSpace(_ device: AVCaptureDevice) {
        guard device.activeColorSpace != .sRGB,
              device.activeFormat.supportedColorSpaces.contains(.sRGB),
              (try? device.lockForConfiguration()) != nil else { return }
        device.activeColorSpace = .sRGB
        device.unlockForConfiguration()
    }
    #endif

    /// On the session queue, inside a configuration block on a device.
    private func applyFrameRate() -> Int {
        #if targetEnvironment(simulator)
        testPattern.setFrameRate(wantedFrameRate)
        return wantedFrameRate
        #else
        guard let device = videoInput?.device else { return 30 }
        if wantedFrameRate > 30,
           let format = Self.format(of: device, preset: currentPreset, fps: wantedFrameRate),
           (try? device.lockForConfiguration()) != nil {
            device.activeFormat = format
            let duration = CMTime(value: 1, timescale: CMTimeScale(wantedFrameRate))
            device.activeVideoMinFrameDuration = duration
            device.activeVideoMaxFrameDuration = duration
            device.unlockForConfiguration()
            return wantedFrameRate
        }
        // The preset's own mode, at its usual 30. (Setting a format by hand
        // switched the session to .inputPriority; this undoes that.)
        if session.sessionPreset != currentPreset, session.canSetSessionPreset(currentPreset) {
            session.sessionPreset = currentPreset
        }
        return 30
        #endif
    }

    /// A camera mode at the preset's size that can run at fps, preferring the
    /// pixel format the video output asks for, so nothing is converted.
    private static func format(of device: AVCaptureDevice, preset: AVCaptureSession.Preset,
                               fps: Int) -> AVCaptureDevice.Format? {
        let (w, h): (Int32, Int32) = preset == .hd1280x720 ? (1280, 720) : (1920, 1080)
        let rate = Double(fps)
        let candidates = device.formats.filter { format in
            let size = CMVideoFormatDescriptionGetDimensions(format.formatDescription)
            return size.width == w && size.height == h
                && format.videoSupportedFrameRateRanges.contains { $0.minFrameRate <= rate && $0.maxFrameRate >= rate - 0.5 }
        }
        let wanted = kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange
        return candidates.first { CMFormatDescriptionGetMediaSubType($0.formatDescription) == wanted } ?? candidates.first
    }

    // MARK: Pairing codes

    /// Look for QR codes in the camera picture (the picture keeps streaming meanwhile).
    func startScanning() {
        sessionQueue.async {
            guard !self.session.outputs.contains(self.codeOutput), self.session.canAddOutput(self.codeOutput) else { return }
            self.session.addOutput(self.codeOutput)
            self.codeOutput.setMetadataObjectsDelegate(self, queue: .main)
            if self.codeOutput.availableMetadataObjectTypes.contains(.qr) {
                self.codeOutput.metadataObjectTypes = [.qr]
            }
        }
    }

    func stopScanning() {
        sessionQueue.async {
            if self.session.outputs.contains(self.codeOutput) { self.session.removeOutput(self.codeOutput) }
        }
    }

    var isUsingFrontCamera: Bool { videoInput?.device.position == .front }

    // MARK: Rotation

    /// Keeps the sent picture level with the horizon however the phone is held,
    /// so a phone on its side sends landscape video.
    private func followRotation(of device: AVCaptureDevice) {
        rotationObservations = []
        let coordinator = AVCaptureDevice.RotationCoordinator(device: device, previewLayer: previewLayer)
        rotationCoordinator = coordinator
        applyRotation()
        rotationObservations = [
            coordinator.observe(\.videoRotationAngleForHorizonLevelCapture, options: [.new]) { [weak self] _, _ in
                DispatchQueue.main.async { self?.applyRotation() }
            },
            coordinator.observe(\.videoRotationAngleForHorizonLevelPreview, options: [.new]) { [weak self] _, _ in
                DispatchQueue.main.async { self?.applyRotation() }
            },
        ]
    }

    private func applyRotation() {
        guard let coordinator = rotationCoordinator else { return }
        let preview = coordinator.videoRotationAngleForHorizonLevelPreview
        let capture = coordinator.videoRotationAngleForHorizonLevelCapture
        if let connection = previewLayer.connection, connection.isVideoRotationAngleSupported(preview) {
            connection.videoRotationAngle = preview
        }
        sessionQueue.async {
            if let connection = self.videoOutput.connection(with: .video), connection.isVideoRotationAngleSupported(capture) {
                connection.videoRotationAngle = capture
            }
        }
    }

    // MARK: Lens controls

    var maxZoom: CGFloat {
        guard let device = videoInput?.device else { return 1 }
        return min(device.maxAvailableVideoZoomFactor, 10)
    }

    func setZoom(_ factor: CGFloat) {
        sessionQueue.async {
            guard let device = self.videoInput?.device else { return }
            let clamped = max(device.minAvailableVideoZoomFactor, min(factor, min(device.maxAvailableVideoZoomFactor, 10)))
            guard (try? device.lockForConfiguration()) != nil else { return }
            device.videoZoomFactor = clamped
            device.unlockForConfiguration()
        }
    }

    func setTorch(_ on: Bool) {
        sessionQueue.async {
            guard let device = self.videoInput?.device, device.hasTorch, device.isTorchModeSupported(on ? .on : .off) else { return }
            guard (try? device.lockForConfiguration()) != nil else { return }
            device.torchMode = on ? .on : .off
            device.unlockForConfiguration()
        }
    }

    /// Focus and expose for a point tapped on the preview. Call on the main queue.
    func focus(atLayerPoint layerPoint: CGPoint) {
        let point = previewLayer.captureDevicePointConverted(fromLayerPoint: layerPoint)
        sessionQueue.async {
            guard let device = self.videoInput?.device, (try? device.lockForConfiguration()) != nil else { return }
            if device.isFocusPointOfInterestSupported {
                device.focusPointOfInterest = point
                device.focusMode = device.isFocusModeSupported(.continuousAutoFocus) ? .continuousAutoFocus : .autoFocus
            }
            if device.isExposurePointOfInterestSupported {
                device.exposurePointOfInterest = point
                device.exposureMode = device.isExposureModeSupported(.continuousAutoExposure) ? .continuousAutoExposure : .autoExpose
            }
            device.unlockForConfiguration()
        }
    }
}

extension CameraController: AVCaptureVideoDataOutputSampleBufferDelegate, AVCaptureAudioDataOutputSampleBufferDelegate {
    func captureOutput(_ output: AVCaptureOutput, didOutput sampleBuffer: CMSampleBuffer, from connection: AVCaptureConnection) {
        if output === videoOutput {
            guard let buffer = CMSampleBufferGetImageBuffer(sampleBuffer) else { return }
            onVideoFrame?(buffer, CMSampleBufferGetPresentationTimeStamp(sampleBuffer))
        } else if output === audioOutput, let onAudio {
            if let pcm = audioPacker.pack(sampleBuffer) {
                onAudio(pcm, CMSampleBufferGetPresentationTimeStamp(sampleBuffer))
            }
        }
    }
}

extension CameraController: AVCaptureMetadataOutputObjectsDelegate {
    func metadataOutput(_ output: AVCaptureMetadataOutput, didOutput metadataObjects: [AVMetadataObject], from connection: AVCaptureConnection) {
        for case let code as AVMetadataMachineReadableCodeObject in metadataObjects {
            if let text = code.stringValue { onCode?(text) }
        }
    }
}

/// Converts whatever the microphone delivers to 16-bit mono at 48 kHz.
final class AudioPacker {
    let outputFormat = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: 48_000, channels: 1, interleaved: true)!
    private var converter: AVAudioConverter?
    private var converterInput: AVAudioFormat?

    func pack(_ sample: CMSampleBuffer) -> Data? {
        guard let description = CMSampleBufferGetFormatDescription(sample),
              let streamDescription = CMAudioFormatDescriptionGetStreamBasicDescription(description) else { return nil }
        var asbd = streamDescription.pointee
        guard let inputFormat = AVAudioFormat(streamDescription: &asbd) else { return nil }
        let frames = CMSampleBufferGetNumSamples(sample)
        guard frames > 0,
              let input = AVAudioPCMBuffer(pcmFormat: inputFormat, frameCapacity: AVAudioFrameCount(frames)) else { return nil }
        input.frameLength = AVAudioFrameCount(frames)
        guard CMSampleBufferCopyPCMDataIntoAudioBufferList(sample, at: 0, frameCount: Int32(frames), into: input.mutableAudioBufferList) == noErr else { return nil }

        if inputFormat.commonFormat == .pcmFormatInt16, inputFormat.sampleRate == 48_000,
           inputFormat.channelCount == 1, let channel = input.int16ChannelData {
            return Data(bytes: channel[0], count: Int(input.frameLength) * 2)
        }
        if converter == nil || converterInput != inputFormat {
            converter = AVAudioConverter(from: inputFormat, to: outputFormat)
            converterInput = inputFormat
        }
        guard let converter else { return nil }
        let capacity = AVAudioFrameCount(Double(frames) * 48_000 / inputFormat.sampleRate) + 64
        guard let output = AVAudioPCMBuffer(pcmFormat: outputFormat, frameCapacity: capacity) else { return nil }
        var supplied = false
        var error: NSError?
        let status = converter.convert(to: output, error: &error) { _, inputStatus in
            if supplied {
                inputStatus.pointee = .noDataNow
                return nil
            }
            supplied = true
            inputStatus.pointee = .haveData
            return input
        }
        guard status != .error, output.frameLength > 0, let channel = output.int16ChannelData else { return nil }
        return Data(bytes: channel[0], count: Int(output.frameLength) * 2)
    }
}

#if targetEnvironment(simulator)
/// The simulator has no camera: a moving bar over a grey ramp with blue, neutral
/// and red bands (to check colour comes through), and a 440 Hz tone.
final class TestPattern {
    private var videoTimer: DispatchSourceTimer?
    private var audioTimer: DispatchSourceTimer?
    private var frameIndex = 0
    private var phase = 0.0
    private var gradient: [UInt8] = []

    func setFrameRate(_ fps: Int) {
        videoTimer?.schedule(deadline: .now(), repeating: .nanoseconds(1_000_000_000 / max(1, fps)))
    }

    func start(width: Int, height: Int, fps: Int, audio: Bool, queue: DispatchQueue,
               onFrame: @escaping (CVPixelBuffer, CMTime) -> Void,
               onAudio: @escaping (Data, CMTime) -> Void) {
        videoTimer?.cancel()
        audioTimer?.cancel()
        gradient = (0..<width).map { UInt8(16 + $0 * 219 / max(1, width - 1)) }

        let video = DispatchSource.makeTimerSource(queue: queue)
        video.schedule(deadline: .now(), repeating: .nanoseconds(1_000_000_000 / max(1, fps)))
        video.setEventHandler { [weak self] in
            guard let self, let buffer = self.makeFrame(width: width, height: height) else { return }
            self.frameIndex += 1
            onFrame(buffer, CMClockGetTime(CMClockGetHostTimeClock()))
        }
        video.resume()
        videoTimer = video

        if audio {
            let sound = DispatchSource.makeTimerSource(queue: DispatchQueue(label: "wispcam.testtone"))
            sound.schedule(deadline: .now(), repeating: .milliseconds(20))
            sound.setEventHandler { [weak self] in
                guard let self else { return }
                var samples = [Int16](repeating: 0, count: 960)
                for i in samples.indices {
                    samples[i] = Int16(3000 * sin(self.phase))
                    self.phase += 2 * Double.pi * 440 / 48_000
                }
                self.phase = self.phase.truncatingRemainder(dividingBy: 2 * Double.pi)
                let data = samples.withUnsafeBufferPointer { Data(buffer: $0) }
                onAudio(data, CMClockGetTime(CMClockGetHostTimeClock()))
            }
            sound.resume()
            audioTimer = sound
        }
    }

    func resume() {}

    private func makeFrame(width: Int, height: Int) -> CVPixelBuffer? {
        var buffer: CVPixelBuffer?
        let attributes = [kCVPixelBufferIOSurfacePropertiesKey as String: [String: Any]()] as CFDictionary
        CVPixelBufferCreate(nil, width, height, kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange, attributes, &buffer)
        guard let buffer else { return nil }
        CVPixelBufferLockBaseAddress(buffer, [])
        defer { CVPixelBufferUnlockBaseAddress(buffer, []) }
        guard let luma = CVPixelBufferGetBaseAddressOfPlane(buffer, 0)?.assumingMemoryBound(to: UInt8.self),
              let chroma = CVPixelBufferGetBaseAddressOfPlane(buffer, 1)?.assumingMemoryBound(to: UInt8.self) else { return nil }
        let lumaStride = CVPixelBufferGetBytesPerRowOfPlane(buffer, 0)
        let chromaStride = CVPixelBufferGetBytesPerRowOfPlane(buffer, 1)
        let barX = (frameIndex * 12) % max(1, width - 40)
        gradient.withUnsafeBufferPointer { row in
            for y in 0..<height {
                let line = luma + y * lumaStride
                memcpy(line, row.baseAddress!, width)
                memset(line + barX, 235, 40)
            }
        }
        // NV12 chroma: interleaved Cb, Cr at half resolution.
        let bands: [(UInt8, UInt8)] = [(170, 110), (128, 128), (100, 180)]
        let rows = height / 2
        for y in 0..<rows {
            let (cb, cr) = bands[min(2, y * 3 / max(1, rows))]
            let line = chroma + y * chromaStride
            for x in stride(from: 0, to: width, by: 2) {
                line[x] = cb
                line[x + 1] = cr
            }
        }
        return buffer
    }
}
#endif
