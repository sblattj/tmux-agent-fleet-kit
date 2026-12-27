// Runs the test button's steps against a made-up Mac. Its own program: it is never part of the app.
import CoreGraphics
import Foundation

@MainActor final class FakeMac: Mac {
    // what this Mac is like
    var screen = true, access = true
    var pictureLeaks = false, nameLeaks = false, clickLeaks = false  // works although the switch is off
    var target: Target? = Target(windowID: 7, frame: CGRect(x: 100, y: 100, width: 400, height: 300))
    var front = true, coveredAfterClick = false, frontNeedsHelp = false
    var role = "AXTextArea", isTextEdit = true
    var resetsHardware = false, resetsSession = true
    var humanAt: Double?       // the human touches the mouse at this time
    var onlyHardware = false, onlySession = false  // that touch shows on one clock only
    var switchesAwayAtLook: Int?  // the human goes to another app while macOS answers this look at the element
    var looks = 0, letterWentElsewhere = false
    var at = CGPoint(x: 5, y: 5)
    var dropsLetter = false
    // what happened
    var now = 0.0, lastHardware = 0.0, lastSession = 0.0
    var characters = 0
    var did: [String] = []

    func screenRecordingOn() -> Bool { screen }
    func accessibilityOn() -> Bool { access }
    func textEditWindow() -> Target? { target }
    func bringTextEditForward() { did.append("forward"); if frontNeedsHelp { front = true } }
    func isInFront(_ t: Target, at point: CGPoint) -> Bool {
        front && t == target && !(coveredAfterClick && did.contains("click"))
    }
    func picture(of t: Target) async throws -> String {
        did.append("picture")
        guard screen || pictureLeaks else { throw Failed(why: "declined") }
        return "400 x 300 points"
    }
    func element(at point: CGPoint) throws -> Element {
        if !did.contains("name") { did.append("name") }
        looks += 1
        if looks == switchesAwayAtLook { front = false }
        guard access || nameLeaks else { throw Failed(why: "may not ask") }
        return Element(isTextEdit: isTextEdit, role: role, describedAs: "text", window: "Untitled", characters: characters)
    }
    func idle() -> Idle {
        if let h = humanAt, now >= h {
            if !onlySession { lastHardware = max(lastHardware, h) }
            if !onlyHardware { lastSession = max(lastSession, h) }
        }
        return Idle(hardware: now - lastHardware, session: now - lastSession)
    }
    func pointer() -> CGPoint { at }
    private func sent() {
        if resetsHardware { lastHardware = now }
        if resetsSession { lastSession = now }
    }
    func click(at point: CGPoint) throws {
        did.append("click")
        if access || clickLeaks { at = point; sent() }
    }
    func typeLetterX() throws {
        did.append("letter")
        if !front { letterWentElsewhere = true }
        if access && !dropsLetter { characters += 1; sent() }
    }
    func sleep(_ seconds: Double) async { now += seconds }
}

@main @MainActor struct Checks {
    static var count = 0, failed = 0

    static func check(_ name: String, _ ok: Bool, _ lines: [Line] = []) {
        count += 1
        if ok { return }
        failed += 1
        print("FAIL \(name)")
        for l in lines { print("    \(l.step): \(l.outcome.rawValue): \(l.text)") }
    }

    static func press(_ change: (FakeMac) -> Void) async -> (FakeMac, [Line], (String) -> Line?) {
        let mac = FakeMac()
        change(mac)
        let lines = await runTestButton(mac) { _ in }
        return (mac, lines, { step in lines.first { $0.step == step } })
    }

    static func main() async {
        var (mac, lines, line) = await press { _ in }
        check("switches on: all four work", ["Picture", "Name", "Click", "Letter"].allSatisfy { line($0)?.outcome == .worked }, lines)
        check("switches on: this order", mac.did == ["forward", "picture", "name", "click", "letter"], lines)
        check("one letter", mac.characters == 1 && line("Letter")!.text.contains("from 0 to 1"), lines)
        check("no warning", line("STOP") == nil && line("Not complete") == nil, lines)
        for step in ["Click", "Letter"] {
            check("\(step): hardware not reset", line(step)!.text.contains("after: not reset; session"), lines)
            check("\(step): session reset", line(step)!.text.hasSuffix("it was RESET"), lines)
        }

        (mac, lines, line) = await press { $0.resetsHardware = true; $0.resetsSession = false }
        for step in ["Click", "Letter"] {
            check("\(step): hardware reset", line(step)!.text.contains("it was RESET; session"), lines)
            check("\(step): session not reset", line(step)!.text.hasSuffix("not reset"), lines)
        }

        // the control run: everything is tried although both switches are off, and nothing works
        (mac, lines, line) = await press { $0.screen = false; $0.access = false }
        check("off: all tried", mac.did == ["forward", "picture", "name", "click", "letter"], lines)
        check("off: picture, name, click fail", ["Picture", "Name", "Click"].allSatisfy { line($0)?.outcome == .failed }, lines)
        check("off: the human looks for the letter", line("Letter")?.outcome == .sent && mac.characters == 0, lines)
        check("off: control is complete, no warning", line("STOP") == nil && line("Not complete") == nil, lines)

        // something works with its switch off
        for (name, leak) in [("Picture", \FakeMac.pictureLeaks), ("Name", \.nameLeaks), ("Click", \.clickLeaks)] {
            (mac, lines, line) = await press { $0.screen = false; $0.access = false; $0[keyPath: leak] = true }
            check("off but \(name) works: says stop", line("STOP")?.text.contains(name) == true, lines)
        }
        (mac, lines, line) = await press { $0.screen = false }
        check("only screen off: no stop", line("STOP") == nil && line("Picture")?.outcome == .failed, lines)
        (mac, lines, line) = await press { $0.access = false }
        check("only accessibility off: no stop", line("STOP") == nil && line("Picture")?.outcome == .worked, lines)

        // no click or letter goes out
        let quiet: [(String, (FakeMac) -> Void)] = [
            ("no TextEdit window", { $0.target = nil }),
            ("not in front", { $0.front = false }),
            ("not in front, switches off", { $0.front = false; $0.screen = false; $0.access = false }),
            ("a button in the middle", { $0.role = "AXButton" }),
            ("another app's text area", { $0.isTextEdit = false }),
            ("the human moved in the countdown", { $0.humanAt = 3 }),
            ("moved, seen by the hardware clock only", { $0.humanAt = 3; $0.onlyHardware = true }),
            ("moved, seen by the session clock only", { $0.humanAt = 3; $0.onlySession = true }),
            ("a document with text in it", { $0.characters = 5000 }),
        ]
        for (name, change) in quiet {
            (mac, lines, line) = await press(change)
            check("\(name): nothing sent", !mac.did.contains("click") && !mac.did.contains("letter"), lines)
            check("\(name): says so", line("Not complete") != nil && lines.contains { $0.outcome == .notTried }, lines)
        }
        (mac, lines, line) = await press { $0.front = false; $0.frontNeedsHelp = true }
        check("brought forward first", line("Click")?.outcome == .worked, lines)

        (mac, lines, line) = await press { $0.humanAt = 1 }
        check("letting go of the mouse after the press is fine", line("Click")?.outcome == .worked, lines)

        // between click and letter
        (mac, lines, line) = await press { $0.coveredAfterClick = true }
        check("covered after the click: no letter", !mac.did.contains("letter") && line("Letter")?.outcome == .notTried, lines)
        (mac, lines, line) = await press { $0.humanAt = 7.5 }
        check("human moved after the click: no letter", mac.did.contains("click") && !mac.did.contains("letter"), lines)

        // the human goes to another app while macOS is still answering, at whichever look
        for n in 1...6 {
            (mac, lines, line) = await press { $0.switchesAwayAtLook = n }
            check("switched away at look \(n): no letter elsewhere", !mac.letterWentElsewhere, lines)
        }

        (mac, lines, line) = await press { $0.dropsLetter = true }
        check("letter lost", line("Letter")?.outcome == .failed, lines)
        (mac, lines, line) = await press { $0.at = CGPoint(x: 300, y: 250) }
        check("pointer already there: can't tell", line("Click")?.outcome == .sent, lines)

        print("\(count) checks, \(failed) failed")
        exit(failed == 0 ? 0 : 1)
    }
}
