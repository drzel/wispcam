import CoreMedia
import Foundation
import VideoToolbox

/// Hardware H.264 encoder producing Annex B access units (start codes, with the
/// SPS/PPS in front of every keyframe), ready to send as they are.
final class VideoEncoder {
    /// Called on VideoToolbox's thread.
    var onAccessUnit: ((Data, Bool, CMTime) -> Void)?

    // Used only on the capture thread.
    private var session: VTCompressionSession?
    private var width = 0
    private var height = 0

    private let lock = NSLock()
    private var generation = 0          // bumped for each new session; older output is dropped
    private var restartPending = false
    private var forceKeyframe = true
    private var targetBitrate = 8_000_000
    private var bitrateChanged = false
    private var frames = 30             // frame rate the camera runs at
    private var size = (width: 0, height: 0)

    var bitrate: Int {
        get { lock.withLock { targetBitrate } }
        set {
            lock.withLock {
                if targetBitrate != newValue {
                    targetBitrate = newValue
                    bitrateChanged = true
                }
            }
        }
    }

    /// The camera's frame rate, for the next session (set it before restart()).
    /// Above 30 the bitrate goes up by half, so each frame keeps most of its detail.
    var frameRate: Int {
        get { lock.withLock { frames } }
        set { lock.withLock { frames = newValue } }
    }

    /// Call with the lock held.
    private var effectiveBitrate: Int { frames > 30 ? targetBitrate * 3 / 2 : targetBitrate }

    var currentSize: (width: Int, height: Int) { lock.withLock { size } }

    func requestKeyframe() {
        lock.withLock { forceKeyframe = true }
    }

    /// Start over for a new computer: a fresh session, so nothing encoded for
    /// the previous one comes out, beginning with a keyframe.
    func restart() {
        lock.withLock {
            restartPending = true
            forceKeyframe = true
            generation += 1  // from now on, output of the old session is dropped
        }
    }

    deinit {
        if let session { VTCompressionSessionInvalidate(session) }
    }

    /// Call on one thread only (the capture queue).
    func encode(_ pixelBuffer: CVPixelBuffer, time: CMTime) {
        let w = CVPixelBufferGetWidth(pixelBuffer)
        let h = CVPixelBufferGetHeight(pixelBuffer)
        let restartNow = lock.withLock { () -> Bool in
            defer { restartPending = false }
            return restartPending
        }
        if restartNow, let old = session {
            VTCompressionSessionInvalidate(old)
            session = nil
        }
        if session == nil || w != width || h != height {
            makeSession(width: w, height: h)
        }
        guard let session else { return }

        let (keyframe, newBitrate, current) = lock.withLock { () -> (Bool, Int?, Int) in
            defer { forceKeyframe = false; bitrateChanged = false }
            return (forceKeyframe, bitrateChanged ? effectiveBitrate : nil, generation)
        }
        if let newBitrate { Self.apply(bitrate: newBitrate, to: session) }

        let properties: CFDictionary? = keyframe
            ? [kVTEncodeFrameOptionKey_ForceKeyFrame as String: true] as CFDictionary
            : nil
        let status = VTCompressionSessionEncodeFrame(
            session,
            imageBuffer: pixelBuffer,
            presentationTimeStamp: time,
            duration: .invalid,
            frameProperties: properties,
            infoFlagsOut: nil
        ) { [weak self] status, _, sample in
            guard status == noErr, let sample, let self,
                  self.lock.withLock({ self.generation == current }) else { return }
            let isKey = Self.isKeyframe(sample)
            let data = Self.annexB(sample, parameterSets: isKey)
            self.onAccessUnit?(data, isKey, CMSampleBufferGetPresentationTimeStamp(sample))
        }
        if status == kVTInvalidSessionErr {
            // Happens after the app was in the background; start a fresh session.
            VTCompressionSessionInvalidate(session)
            self.session = nil
        }
        if status != noErr {
            requestKeyframe()
        }
    }

    private func makeSession(width w: Int, height h: Int) {
        if let session {
            VTCompressionSessionCompleteFrames(session, untilPresentationTimeStamp: .invalid)
            VTCompressionSessionInvalidate(session)
        }
        session = nil
        lock.withLock { generation += 1 }

        // Apple's low-latency mode, made for video calls: every frame comes out
        // straight away. Not every encoder has it (the simulator's doesn't).
        var newSession: VTCompressionSession?
        var lowLatency = true
        var status = Self.create(width: w, height: h, lowLatency: true, &newSession)
        if status != noErr {
            lowLatency = false
            status = Self.create(width: w, height: h, lowLatency: false, &newSession)
        }
        guard status == noErr, let newSession else { return }

        func set(_ key: CFString, _ value: CFTypeRef) {
            VTSessionSetProperty(newSession, key: key, value: value)
        }
        set(kVTCompressionPropertyKey_RealTime, kCFBooleanTrue)
        set(kVTCompressionPropertyKey_ProfileLevel,
            lowLatency ? kVTProfileLevel_H264_ConstrainedHigh_AutoLevel : kVTProfileLevel_H264_High_AutoLevel)
        // No B-frames, and no holding frames back: each one can be shown as soon as it arrives.
        set(kVTCompressionPropertyKey_AllowFrameReordering, kCFBooleanFalse)
        set(kVTCompressionPropertyKey_MaxFrameDelayCount, NSNumber(value: 0))
        let (bitrate, fps) = lock.withLock { () -> (Int, Int) in
            bitrateChanged = false
            forceKeyframe = true
            return (effectiveBitrate, frames)
        }
        set(kVTCompressionPropertyKey_ExpectedFrameRate, NSNumber(value: fps))
        set(kVTCompressionPropertyKey_MaxKeyFrameIntervalDuration, NSNumber(value: 2))
        // Label the colours as the camera's plain HD (BT.709), so apps on the
        // computer don't have to guess how to turn the video back into RGB.
        set(kVTCompressionPropertyKey_ColorPrimaries, kCVImageBufferColorPrimaries_ITU_R_709_2)
        set(kVTCompressionPropertyKey_TransferFunction, kCVImageBufferTransferFunction_ITU_R_709_2)
        set(kVTCompressionPropertyKey_YCbCrMatrix, kCVImageBufferYCbCrMatrix_ITU_R_709_2)
        Self.apply(bitrate: bitrate, to: newSession)
        VTCompressionSessionPrepareToEncodeFrames(newSession)

        session = newSession
        width = w
        height = h
        lock.withLock { size = (w, h) }
    }

    private static func create(width: Int, height: Int, lowLatency: Bool,
                               _ session: inout VTCompressionSession?) -> OSStatus {
        let specification = lowLatency
            ? [kVTVideoEncoderSpecification_EnableLowLatencyRateControl as String: true] as CFDictionary
            : nil
        return VTCompressionSessionCreate(
            allocator: kCFAllocatorDefault,
            width: Int32(width),
            height: Int32(height),
            codecType: kCMVideoCodecType_H264,
            encoderSpecification: specification,
            imageBufferAttributes: nil,
            compressedDataAllocator: nil,
            outputCallback: nil,
            refcon: nil,
            compressionSessionOut: &session
        )
    }

    private static func apply(bitrate: Int, to session: VTCompressionSession) {
        VTSessionSetProperty(session, key: kVTCompressionPropertyKey_AverageBitRate, value: NSNumber(value: bitrate))
        // Hard ceiling: 1.5x the average over any one second.
        let limits = [NSNumber(value: bitrate / 8 * 3 / 2), NSNumber(value: 1)] as CFArray
        VTSessionSetProperty(session, key: kVTCompressionPropertyKey_DataRateLimits, value: limits)
    }

    private static func isKeyframe(_ sample: CMSampleBuffer) -> Bool {
        guard let attachments = CMSampleBufferGetSampleAttachmentsArray(sample, createIfNecessary: false) as? [[CFString: Any]],
              let first = attachments.first else { return true }
        return !(first[kCMSampleAttachmentKey_NotSync] as? Bool ?? false)
    }

    /// VideoToolbox gives length-prefixed NAL units; decoders reading a stream want start codes.
    private static func annexB(_ sample: CMSampleBuffer, parameterSets: Bool) -> Data {
        let startCode: [UInt8] = [0, 0, 0, 1]
        var out = Data()
        if parameterSets, let format = CMSampleBufferGetFormatDescription(sample) {
            var count = 0
            CMVideoFormatDescriptionGetH264ParameterSetAtIndex(
                format, parameterSetIndex: 0, parameterSetPointerOut: nil,
                parameterSetSizeOut: nil, parameterSetCountOut: &count, nalUnitHeaderLengthOut: nil)
            for index in 0..<count {
                var pointer: UnsafePointer<UInt8>?
                var length = 0
                let status = CMVideoFormatDescriptionGetH264ParameterSetAtIndex(
                    format, parameterSetIndex: index, parameterSetPointerOut: &pointer,
                    parameterSetSizeOut: &length, parameterSetCountOut: nil, nalUnitHeaderLengthOut: nil)
                if status == noErr, let pointer {
                    out.append(contentsOf: startCode)
                    out.append(pointer, count: length)
                }
            }
        }
        guard let block = CMSampleBufferGetDataBuffer(sample) else { return out }
        let total = CMBlockBufferGetDataLength(block)
        var bytes = [UInt8](repeating: 0, count: total)
        guard CMBlockBufferCopyDataBytes(block, atOffset: 0, dataLength: total, destination: &bytes) == noErr else { return out }
        var offset = 0
        while offset + 4 <= total {
            let length = Int(bytes[offset]) << 24 | Int(bytes[offset + 1]) << 16 | Int(bytes[offset + 2]) << 8 | Int(bytes[offset + 3])
            offset += 4
            guard length > 0, offset + length <= total else { break }
            out.append(contentsOf: startCode)
            out.append(contentsOf: bytes[offset..<offset + length])
            offset += length
        }
        return out
    }
}
