// The menu bar icon and the one window: the two switches as macOS reports them, the test button, its results.
import AppKit
import ApplicationServices

@MainActor final class AppWindow: NSObject, NSApplicationDelegate {
    private let mac = RealMac()
    private var item: NSStatusItem!
    private var window: NSWindow!
    private let screenLabel = NSTextField(labelWithString: "")
    private let accessLabel = NSTextField(labelWithString: "")
    private let status = NSTextField(wrappingLabelWithString: "")
    private let results = NSTextField(wrappingLabelWithString: "")
    private let picture = NSImageView()
    private var testButton: NSButton!
    private var copyButton: NSButton!
    private let idleStatus = "Open TextEdit with a new, empty document, then press the button and take your hands off."

    func applicationDidFinishLaunching(_ note: Notification) {
        item = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
        item.button?.image = NSImage(systemSymbolName: "hand.raised", accessibilityDescription: "Fleet Hands")
        let menu = NSMenu()
        menu.addItem(withTitle: "Show window", action: #selector(showWindow), keyEquivalent: "").target = self
        menu.addItem(withTitle: "Quit Fleet Hands", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        item.menu = menu
        makeWindow()
        readSwitches()
        Timer.scheduledTimer(withTimeInterval: 1, repeats: true) { [weak self] _ in
            MainActor.assumeIsolated { self?.readSwitches() }
        }
        window.makeKeyAndOrderFront(nil)
        FileHandle.standardOutput.write(Data("window open\n".utf8))  // for the test that starts the app
    }

    func applicationShouldHandleReopen(_ app: NSApplication, hasVisibleWindows: Bool) -> Bool {
        showWindow()
        return false
    }

    @objc private func showWindow() {
        NSApp.activate()
        window.makeKeyAndOrderFront(nil)
    }

    private func makeWindow() {
        func button(_ title: String, _ action: Selector) -> NSButton { NSButton(title: title, target: self, action: action) }
        func row(_ views: NSView...) -> NSStackView {
            let s = NSStackView(views: views)
            s.spacing = 10
            return s
        }
        testButton = button("Test in TextEdit", #selector(test))
        copyButton = button("Copy results", #selector(copyResults))
        copyButton.isEnabled = false
        status.stringValue = idleStatus
        results.isSelectable = true
        picture.imageScaling = .scaleProportionallyDown
        picture.imageFrameStyle = .grayBezel
        let about = NSTextField(labelWithString: "Build \(buildNumber), commit \(buildCommit.prefix(12))")
        about.textColor = .secondaryLabelColor
        let stack = NSStackView(views: [
            about,
            row(screenLabel, button("Ask macOS for Screen Recording", #selector(askScreen))),
            row(accessLabel, button("Ask macOS for Accessibility", #selector(askAccess))),
            row(testButton, copyButton),
            status, results, picture,
        ])
        stack.orientation = .vertical
        stack.alignment = .leading
        stack.spacing = 12
        stack.edgeInsets = NSEdgeInsets(top: 16, left: 16, bottom: 16, right: 16)
        stack.translatesAutoresizingMaskIntoConstraints = false
        for v in [status, results] { v.widthAnchor.constraint(equalToConstant: 560).isActive = true }
        picture.widthAnchor.constraint(equalToConstant: 560).isActive = true
        picture.heightAnchor.constraint(equalToConstant: 240).isActive = true
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 592, height: 620),
                          styleMask: [.titled, .closable, .miniaturizable], backing: .buffered, defer: false)
        window.title = "Fleet Hands"
        window.isReleasedWhenClosed = false
        window.isRestorable = false
        window.contentView = stack
        window.center()
    }

    /// Only reads; macOS shows no question for these two.
    private func readSwitches() {
        screenLabel.stringValue = "Screen Recording: \(mac.screenRecordingOn() ? "ON" : "off")"
        accessLabel.stringValue = "Accessibility: \(mac.accessibilityOn() ? "ON" : "off")"
    }

    @objc private func askScreen() { CGRequestScreenCaptureAccess() }

    @objc private func askAccess() {
        _ = AXIsProcessTrustedWithOptions([kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String: true] as CFDictionary)
    }

    @objc private func test() {
        testButton.isEnabled = false
        copyButton.isEnabled = false
        results.stringValue = ""
        picture.image = nil
        mac.show = { [weak self] in self?.picture.image = $0 }
        Task {
            let lines = await runTestButton(mac) { self.status.stringValue = $0 }
            results.stringValue = lines.map { "\($0.step): \($0.outcome.rawValue), \($0.text)." }.joined(separator: "\n")
            status.stringValue = "Done. " + idleStatus
            testButton.isEnabled = true
            copyButton.isEnabled = true
        }
    }

    @objc private func copyResults() {
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString("Fleet Hands build \(buildNumber)\n" + results.stringValue, forType: .string)
    }
}
