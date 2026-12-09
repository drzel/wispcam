import AVFoundation
import SwiftUI
import UIKit

struct ContentView: View {
    @EnvironmentObject private var model: AppModel

    var body: some View {
        ZStack {
            Color.black.ignoresSafeArea()
            if model.permission == .denied {
                PermissionNeededView()
            } else {
                CameraPreview(
                    layer: model.camera.previewLayer,
                    onTap: { model.focus(at: $0) },
                    onPinch: { scale, ended in model.pinch(scale: scale, ended: ended) }
                )
                .ignoresSafeArea()
                overlay
            }
            if model.dimmed {
                DimView { model.dimmed = false }
            }
        }
        .statusBarHidden(model.dimmed)
        .persistentSystemOverlays(model.dimmed ? .hidden : .automatic)
        .onAppear { model.start() }
    }

    private var overlay: some View {
        VStack(spacing: 0) {
            HStack(alignment: .top) {
                VStack(alignment: .leading, spacing: 6) {
                    StatusPill(status: model.link)
                    if let notice = model.notice {
                        Label(notice, systemImage: "checkmark.circle.fill")
                            .font(.subheadline.weight(.semibold))
                            .padding(.horizontal, 10)
                            .padding(.vertical, 6)
                            .background(.ultraThinMaterial, in: Capsule())
                    }
                    if !model.stats.isEmpty {
                        Text(model.stats)
                            .font(.caption.monospaced())
                            .foregroundStyle(.white.opacity(0.75))
                            .padding(.horizontal, 10)
                            .padding(.vertical, 4)
                            .background(.ultraThinMaterial, in: Capsule())
                    }
                }
                Spacer()
                if model.zoom > 1.01 {
                    Text(String(format: "%.1f×", model.zoom))
                        .font(.subheadline.weight(.semibold).monospacedDigit())
                        .padding(.horizontal, 10)
                        .padding(.vertical, 6)
                        .background(.ultraThinMaterial, in: Capsule())
                }
            }
            .padding(.horizontal, 16)
            .padding(.top, 8)

            if model.scanning {
                ScanOverlay(hint: model.scanHint, cancel: model.stopPairing)
            } else {
                Spacer()

                if model.link.state != .streaming {
                    WaitingCard(addresses: model.addresses, trustedCount: model.trustedCount,
                                pair: model.startPairing, forget: model.forgetComputers)
                        .padding(.horizontal, 16)
                        .padding(.bottom, 12)
                }
                ViewThatFits(in: .horizontal) {
                    ControlBar(compact: false)
                    ControlBar(compact: true)
                }
                .padding(.horizontal, 12)
                .padding(.bottom, 12)
            }
        }
        .foregroundStyle(.white)
    }
}

struct ScanOverlay: View {
    let hint: String?
    let cancel: () -> Void

    var body: some View {
        VStack(spacing: 16) {
            Spacer()
            RoundedRectangle(cornerRadius: 24, style: .continuous)
                .strokeBorder(.white.opacity(0.9), lineWidth: 3)
                .frame(width: 240, height: 240)
                .accessibilityHidden(true)
            Text("Point this phone at the pairing code on your computer")
                .font(.headline)
                .multilineTextAlignment(.center)
                .padding(.horizontal, 12)
                .padding(.vertical, 8)
                .background(.ultraThinMaterial, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
            if let hint {
                Text(hint)
                    .font(.subheadline)
                    .foregroundStyle(.yellow)
                    .multilineTextAlignment(.center)
                    .padding(.horizontal, 12)
                    .padding(.vertical, 8)
                    .background(.ultraThinMaterial, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
            }
            Spacer()
            Button("Cancel", action: cancel)
                .font(.headline)
                .frame(minWidth: 120, minHeight: 44)
                .background(.ultraThinMaterial, in: Capsule())
        }
        .padding(24)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }
}

struct StatusPill: View {
    let status: LinkServer.Status

    var body: some View {
        HStack(spacing: 8) {
            Circle().fill(color).frame(width: 9, height: 9)
            Text(text).font(.subheadline.weight(.semibold)).lineLimit(1)
        }
        .padding(.leading, 10)
        .padding(.trailing, 12)
        .padding(.vertical, 6)
        .background(.ultraThinMaterial, in: Capsule())
    }

    private var color: Color {
        switch status.state {
        case .streaming: return .green
        case .failed: return .red
        default: return .orange
        }
    }

    private var text: String {
        let computer = status.computer ?? "computer"
        switch status.state {
        case .starting: return "Starting"
        case .unpaired: return "Not paired"
        case .waiting: return "Waiting for computer"
        case .streaming: return "Live · \(computer) · \(status.viaUSB ? "USB" : "Wi-Fi")"
        case .failed(let message): return message
        }
    }
}

struct WaitingCard: View {
    let addresses: [String]
    let trustedCount: Int
    let pair: () -> Void
    let forget: () -> Void
    @State private var confirmForget = false

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            if trustedCount == 0 {
                Text("Pair with your computer").font(.headline)
                Text("Open WispCam on your computer and choose **Pair a phone** (or run **wispcam --pair**), then scan the code it shows.")
                    .font(.subheadline)
                    .foregroundStyle(.white.opacity(0.75))
                Button(action: pair) {
                    Label("Scan pairing code", systemImage: "qrcode.viewfinder")
                        .font(.headline)
                        .frame(maxWidth: .infinity, minHeight: 44)
                }
                .buttonStyle(.borderedProminent)
                .padding(.top, 4)
                Link("Get WispCam for your computer", destination: URL(string: "https://github.com/drzel/wispcam")!)
                    .font(.footnote.weight(.semibold))
            } else {
                Text("Waiting for your computer").font(.headline)
                Text("WispCam on your computer connects by itself over the same Wi-Fi network, or through a USB cable.")
                    .font(.subheadline)
                    .foregroundStyle(.white.opacity(0.75))
                if !addresses.isEmpty {
                    Text("This phone: \(addresses.joined(separator: ", "))")
                        .font(.footnote.monospaced())
                        .foregroundStyle(.white.opacity(0.6))
                }
                HStack {
                    Button("Pair another computer", action: pair)
                        .font(.footnote.weight(.semibold))
                    Spacer()
                    Button("Forget computers", role: .destructive) { confirmForget = true }
                        .font(.footnote)
                }
            }
        }
        .confirmationDialog("Forget paired computers?", isPresented: $confirmForget, titleVisibility: .visible) {
            Button("Forget \(trustedCount == 1 ? "1 computer" : "\(trustedCount) computers")", role: .destructive, action: forget)
        } message: {
            Text("They won’t be able to connect until you scan their pairing code again.")
        }
        .frame(maxWidth: 520, alignment: .leading)
        .padding(16)
        .background(.ultraThinMaterial, in: RoundedRectangle(cornerRadius: 18, style: .continuous))
    }
}

struct ControlBar: View {
    @EnvironmentObject private var model: AppModel
    let compact: Bool

    var body: some View {
        HStack(spacing: 8) {
            Menu {
                Picker("Camera", selection: $model.cameraID) {
                    ForEach(model.cameras) { Text($0.name).tag($0.id) }
                }
            } label: {
                ControlLabel(systemImage: "camera.fill", text: compact ? nil : cameraName)
            }
            .accessibilityLabel("Camera: \(cameraName)")

            Menu {
                Picker("Quality", selection: $model.quality) {
                    ForEach(Quality.allCases) { Text($0.rawValue).tag($0) }
                }
            } label: {
                ControlLabel(systemImage: nil, text: model.quality.rawValue)
            }
            .accessibilityLabel("Quality: \(model.quality.rawValue)")

            Button { model.micOn.toggle() } label: {
                ControlLabel(systemImage: model.micOn ? "mic.fill" : "mic.slash.fill", text: nil)
            }
            .accessibilityLabel(model.micOn ? "Microphone on" : "Microphone off")

            if model.torchAvailable {
                Button { model.torchOn.toggle() } label: {
                    ControlLabel(systemImage: model.torchOn ? "flashlight.on.fill" : "flashlight.off.fill", text: nil, highlighted: model.torchOn)
                }
                .accessibilityLabel(model.torchOn ? "Flashlight on" : "Flashlight off")
            }

            Button { model.dimmed = true } label: {
                ControlLabel(systemImage: "moon.fill", text: nil)
            }
            .accessibilityLabel("Dim screen")
        }
    }

    private var cameraName: String {
        model.cameras.first { $0.id == model.cameraID }?.name ?? "Camera"
    }
}

struct ControlLabel: View {
    let systemImage: String?
    let text: String?
    var highlighted = false

    var body: some View {
        HStack(spacing: 6) {
            if let systemImage { Image(systemName: systemImage) }
            if let text { Text(text).lineLimit(1).fixedSize() }
        }
        .font(.system(size: 16, weight: .medium))
        .padding(.horizontal, text == nil ? 0 : 14)
        .frame(minWidth: 44, minHeight: 44)
        .foregroundStyle(highlighted ? Color.black : Color.white)
        .background(
            highlighted ? AnyShapeStyle(Color.yellow) : AnyShapeStyle(.ultraThinMaterial),
            in: RoundedRectangle(cornerRadius: 12, style: .continuous)
        )
    }
}

struct DimView: View {
    let wake: () -> Void

    var body: some View {
        Color.black
            .ignoresSafeArea()
            .overlay(alignment: .bottom) {
                Text("WispCam is on · tap to wake")
                    .font(.footnote)
                    .foregroundStyle(Color(white: 0.28))
                    .padding(.bottom, 40)
            }
            .contentShape(Rectangle())
            .onTapGesture(perform: wake)
    }
}

struct PermissionNeededView: View {
    var body: some View {
        VStack(spacing: 16) {
            Image(systemName: "video.slash.fill").font(.system(size: 48))
            Text("WispCam needs the camera").font(.title2.weight(.semibold))
            Text("Allow camera access in Settings so WispCam can send the picture to your computer.")
                .multilineTextAlignment(.center)
                .foregroundStyle(.white.opacity(0.7))
            Button("Open Settings") {
                if let url = URL(string: UIApplication.openSettingsURLString) { UIApplication.shared.open(url) }
            }
            .buttonStyle(.borderedProminent)
        }
        .foregroundStyle(.white)
        .padding(32)
    }
}

struct CameraPreview: UIViewRepresentable {
    let layer: AVCaptureVideoPreviewLayer
    let onTap: (CGPoint) -> Void
    let onPinch: (CGFloat, Bool) -> Void

    func makeUIView(context: Context) -> PreviewView {
        let view = PreviewView()
        view.backgroundColor = .black
        view.previewLayer = layer
        view.layer.addSublayer(layer)
        view.addGestureRecognizer(UITapGestureRecognizer(target: context.coordinator, action: #selector(Coordinator.tap(_:))))
        view.addGestureRecognizer(UIPinchGestureRecognizer(target: context.coordinator, action: #selector(Coordinator.pinch(_:))))
        return view
    }

    func updateUIView(_ view: PreviewView, context: Context) {
        context.coordinator.parent = self
    }

    func makeCoordinator() -> Coordinator { Coordinator(self) }

    final class Coordinator: NSObject {
        var parent: CameraPreview

        init(_ parent: CameraPreview) { self.parent = parent }

        @objc func tap(_ gesture: UITapGestureRecognizer) {
            parent.onTap(gesture.location(in: gesture.view))
        }

        @objc func pinch(_ gesture: UIPinchGestureRecognizer) {
            let ended = gesture.state == .ended || gesture.state == .cancelled || gesture.state == .failed
            parent.onPinch(gesture.scale, ended)
        }
    }

    final class PreviewView: UIView {
        var previewLayer: AVCaptureVideoPreviewLayer?

        override func layoutSubviews() {
            super.layoutSubviews()
            previewLayer?.frame = bounds
        }
    }
}
