// The Mac as it is: the only file that takes a picture, reads the screen's elements or sends a click or key.
import AppKit
import ApplicationServices
import ScreenCaptureKit

/// Marks the events we send, for the yield check of a later part ("FHnd").
private let ourMark: Int64 = 0x46486E64

@MainActor final class RealMac: Mac {
    /// Where the picture goes: our own window. It is never saved.
    var show: (NSImage) -> Void = { _ in }

    func screenRecordingOn() -> Bool { CGPreflightScreenCaptureAccess() }
    func accessibilityOn() -> Bool { AXIsProcessTrusted() }

    private func textEdit() -> NSRunningApplication? {
        NSRunningApplication.runningApplications(withBundleIdentifier: "com.apple.TextEdit")
            .first { $0.bundleURL?.path == "/System/Applications/TextEdit.app" }
    }

    /// The windows on screen, front to back.
    private func windows() -> [(pid: pid_t, target: Target, layer: Int, alpha: Double)] {
        let list = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID)
        return (list as? [[String: Any]] ?? []).compactMap { w in
            guard let pid = w[kCGWindowOwnerPID as String] as? pid_t,
                  let id = w[kCGWindowNumber as String] as? UInt32,
                  let layer = w[kCGWindowLayer as String] as? Int,
                  let bounds = w[kCGWindowBounds as String] as? NSDictionary,
                  let frame = CGRect(dictionaryRepresentation: bounds) else { return nil }
            return (pid, Target(windowID: id, frame: frame), layer, w[kCGWindowAlpha as String] as? Double ?? 1)
        }
    }

    func textEditWindow() -> Target? {
        guard let pid = textEdit()?.processIdentifier else { return nil }
        return windows().first { $0.pid == pid && $0.layer == 0 && $0.target.frame.height > 60 }?.target
    }

    func bringTextEditForward() {
        guard let app = textEdit() else { return }
        NSApp.yieldActivation(to: app)
        app.activate(from: .current, options: [])
    }

    func isInFront(_ target: Target, at point: CGPoint) -> Bool {
        guard let app = textEdit(), NSWorkspace.shared.frontmostApplication == app else { return false }
        let top = windows().first { $0.alpha > 0 && $0.target.frame.contains(point) }
        return top?.pid == app.processIdentifier && top?.target == target
    }

    func picture(of target: Target) async throws -> String {
        let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)
        guard let window = content.windows.first(where: { $0.windowID == target.windowID }) else {
            throw Failed(why: "macOS doesn't list TextEdit's window for a picture")
        }
        let config = SCStreamConfiguration()
        config.width = Int(window.frame.width)
        config.height = Int(window.frame.height)
        config.showsCursor = false
        let image = try await SCScreenshotManager.captureImage(
            contentFilter: SCContentFilter(desktopIndependentWindow: window), configuration: config)
        show(NSImage(cgImage: image, size: NSSize(width: image.width, height: image.height)))
        return "\(image.width) x \(image.height) points"
    }

    func element(at point: CGPoint) throws -> Element {
        let system = AXUIElementCreateSystemWide()
        AXUIElementSetMessagingTimeout(system, 2)
        var found: AXUIElement?
        let answer = AXUIElementCopyElementAtPosition(system, Float(point.x), Float(point.y), &found)
        guard answer == .success, let element = found else {
            throw Failed(why: answer == .apiDisabled ? "macOS says this app may not ask (Accessibility is off)"
                                                     : "macOS gave no element there (AXError \(answer.rawValue))")
        }
        AXUIElementSetMessagingTimeout(element, 2)
        func value(_ of: AXUIElement, _ key: String) -> CFTypeRef? {
            var v: CFTypeRef?
            return AXUIElementCopyAttributeValue(of, key as CFString, &v) == .success ? v : nil
        }
        var pid: pid_t = 0
        AXUIElementGetPid(element, &pid)
        var title = ""
        if let w = value(element, kAXWindowAttribute), CFGetTypeID(w) == AXUIElementGetTypeID() {
            title = value(w as! AXUIElement, kAXTitleAttribute) as? String ?? ""
        }
        return Element(isTextEdit: pid == textEdit()?.processIdentifier,
                       role: value(element, kAXRoleAttribute) as? String ?? "no role",
                       describedAs: value(element, kAXRoleDescriptionAttribute) as? String ?? "no description",
                       window: title,
                       characters: value(element, kAXNumberOfCharactersAttribute) as? Int)
    }

    func idle() -> Idle {
        let any = CGEventType(rawValue: ~0)!  // kCGAnyInputEventType
        return Idle(hardware: CGEventSource.secondsSinceLastEventType(.hidSystemState, eventType: any),
                    session: CGEventSource.secondsSinceLastEventType(.combinedSessionState, eventType: any))
    }

    func pointer() -> CGPoint { CGEvent(source: nil)?.location ?? .zero }

    private func send(_ events: [CGEvent?]) throws {
        let ready = events.compactMap { $0 }
        guard ready.count == events.count else { throw Failed(why: "macOS didn't make the event") }
        for e in ready {
            e.setIntegerValueField(.eventSourceUserData, value: ourMark)
            e.post(tap: .cgSessionEventTap)
        }
    }

    func click(at point: CGPoint) throws {
        let source = CGEventSource(stateID: .privateState)
        try send([CGEventType.leftMouseDown, .leftMouseUp].map {
            let e = CGEvent(mouseEventSource: source, mouseType: $0, mouseCursorPosition: point, mouseButton: .left)
            e?.setIntegerValueField(.mouseEventClickState, value: 1)
            return e
        })
    }

    func typeLetterX() throws {
        let source = CGEventSource(stateID: .privateState)
        try send([true, false].map {
            let e = CGEvent(keyboardEventSource: source, virtualKey: 7, keyDown: $0)
            e?.flags = []
            e?.keyboardSetUnicodeString(stringLength: 1, unicodeString: [UniChar(0x78)])
            return e
        })
    }

    func sleep(_ seconds: Double) async { try? await Task.sleep(nanoseconds: UInt64(seconds * 1_000_000_000)) }
}
