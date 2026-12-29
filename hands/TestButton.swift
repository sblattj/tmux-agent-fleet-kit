// What the test button does, step by step, with no way to touch the Mac itself: everything goes through `Mac`.
// The app hands in the real one (RealMac.swift); hands/checks/button_checks.swift hands in a made-up one.
//
// The steps are tried with the two switches off as well. That is the control run of the first watched test: only a
// step that was really tried and really failed says something. So a switch that reads "off" never skips a step.
import CoreGraphics
import Foundation

/// TextEdit's front window.
struct Target: Equatable {
    var windowID: UInt32
    var frame: CGRect
    var center: CGPoint { CGPoint(x: frame.midX, y: frame.midY) }
}

/// What macOS says is at a point.
struct Element: Equatable {
    var isTextEdit: Bool
    var role: String
    var describedAs: String
    var window: String
    var characters: Int?
}

/// Seconds since the last input, by macOS's two clocks.
struct Idle: Equatable {
    var hardware: Double
    var session: Double
}

struct Failed: Error { var why: String }

@MainActor protocol Mac {
    func screenRecordingOn() -> Bool
    func accessibilityOn() -> Bool
    func textEditWindow() -> Target?
    func bringTextEditForward()
    /// TextEdit is the active app and its window `target` is the topmost thing at `point`.
    func isInFront(_ target: Target, at point: CGPoint) -> Bool
    /// Takes the picture and shows it in our window; answers its size in words.
    func picture(of target: Target) async throws -> String
    func element(at point: CGPoint) throws -> Element
    func idle() -> Idle
    func pointer() -> CGPoint
    func click(at point: CGPoint) throws
    func typeLetterX() throws
    func sleep(_ seconds: Double) async
}

enum Outcome: String {
    case worked = "WORKED"        // seen to work
    case failed = "DID NOT WORK"  // tried, and macOS said no or nothing changed
    case sent = "SENT"            // tried; look for yourself
    case notTried = "NOT TRIED"
    case note = "NOTE"
}

struct Line: Equatable {
    var step: String
    var outcome: Outcome
    var text: String
}

let countdownSeconds = 5
let handsOff = 4.0      // the click needs this much quiet; the first second or so after the press is for letting go
let settle = 2.0        // wait between click and letter, so the letter's idle time starts from a known value
let letterQuiet = 1.5   // quiet needed before the letter: the click itself may have set the clock back

/// Did the clock go back? Between the two readings it can only grow, unless something counted as input.
func idleVerdict(_ name: String, _ before: Double, _ after: Double) -> String {
    String(format: "%@ idle time %.1f s before, %.1f s after: %@", name, before, after,
           after < before ? "it was RESET" : "not reset")
}

private func idleText(_ before: Idle, _ after: Idle) -> String {
    idleVerdict("hardware", before.hardware, after.hardware) + "; "
        + idleVerdict("session", before.session, after.session)
}

@MainActor func runTestButton(_ mac: Mac, progress: (String) -> Void) async -> [Line] {
    var lines: [Line] = []
    let screen = mac.screenRecordingOn(), access = mac.accessibilityOn()
    lines.append(Line(step: "Switches", outcome: .note,
                      text: "Screen Recording \(screen ? "on" : "off"), Accessibility \(access ? "on" : "off")"))
    func add(_ step: String, _ outcome: Outcome, _ text: String) {
        lines.append(Line(step: step, outcome: outcome, text: text))
    }
    func finish() -> [Line] {
        let through = lines.filter { $0.outcome == .worked }
            .filter { $0.step == "Picture" ? !screen : !access }.map(\.step)
        if !through.isEmpty {
            add("STOP", .note, "with the switch off this still worked: " + through.joined(separator: ", ")
                + ". The later checks would prove nothing. Don't go on; report this")
        }
        let skipped = lines.filter { $0.outcome == .notTried }.map(\.step)
        if !skipped.isEmpty {
            add("Not complete", .note, "not tried: " + skipped.joined(separator: ", ")
                + ". Fix what it says there and press the button again")
        }
        return lines
    }

    guard mac.textEditWindow() != nil else {
        add("Everything", .notTried, "no TextEdit window is open. Open TextEdit with a new, empty document first")
        return finish()
    }
    for left in stride(from: countdownSeconds, to: 0, by: -1) {
        progress("Hands off the mouse and keyboard: \(left)")
        await mac.sleep(1)
    }
    progress("Testing. Hands off until the results show.")
    mac.bringTextEditForward()
    await mac.sleep(0.5)
    guard let target = mac.textEditWindow() else {
        add("Everything", .notTried, "TextEdit's window is gone")
        return finish()
    }
    let point = target.center

    do { add("Picture", .worked, "\(try await mac.picture(of: target)), shown below. It must show TextEdit only") }
    catch { add("Picture", .failed, why(error)) }

    /// Why no click or key may go out now, or nil. Asked right before each of the two, with nothing slow after it:
    /// naming the element can take seconds, so it comes first, and who is in front and the idle time come last.
    func blocked(quiet: Double) -> String? {
        if access {  // with the switch off macOS won't say what is there, and the click should go nowhere
            guard let e = try? mac.element(at: point) else { return "macOS didn't say what is in the middle of the window" }
            guard e.isTextEdit, e.role == "AXTextArea" else {
                return "the middle of the window is not TextEdit's text area but \(e.role)"
            }
            guard e.characters == 0 else {
                return "the document is not empty. Use a new one, or delete its text"
            }
        }
        guard mac.isInFront(target, at: point) else {
            return "TextEdit is not in front, or something covers the middle of its window (a macOS question, maybe)"
        }
        let idle = mac.idle()
        if min(idle.hardware, idle.session) < quiet {
            return "the mouse or keyboard was used during the test"
        }
        return nil
    }

    do {
        let e = try mac.element(at: point)
        let window = e.window.isEmpty ? "no window title" : "window \"\(e.window)\""
        add("Name", .worked, "\(e.role) (\(e.describedAs)), \(window), \(e.isTextEdit ? "TextEdit" : "NOT TextEdit")")
    } catch { add("Name", .failed, why(error)) }

    if let reason = blocked(quiet: handsOff) {
        add("Click", .notTried, reason)
        add("Letter", .notTried, "the click was not tried")
        return finish()
    }
    let pointerBefore = mac.pointer()
    let beforeClick = mac.idle()
    do { try mac.click(at: point) } catch {
        add("Click", .failed, why(error))
        add("Letter", .notTried, "the click could not be sent")
        return finish()
    }
    await mac.sleep(0.3)
    let clickIdle = idleText(beforeClick, mac.idle())
    let pointerAfter = mac.pointer()
    if near(pointerBefore, point) {
        add("Click", .sent, "the pointer was already there, so I can't tell if it arrived. " + clickIdle)
    } else if near(pointerAfter, point) {
        add("Click", .worked, "the pointer jumped to the middle of the window (that doesn't show that TextEdit took the click). " + clickIdle)
    } else {
        add("Click", .failed, "sent, but the pointer did not move there. " + clickIdle)
    }

    await mac.sleep(settle)
    if let reason = blocked(quiet: letterQuiet) {
        add("Letter", .notTried, reason)
        return finish()
    }
    let beforeLetter = mac.idle()
    do { try mac.typeLetterX() } catch {
        add("Letter", .failed, why(error))
        return finish()
    }
    await mac.sleep(0.3)
    let letterIdle = idleText(beforeLetter, mac.idle())
    if access, let n = (try? mac.element(at: point))?.characters {  // it was empty, or blocked() had stopped us
        add("Letter", n == 1 ? .worked : .failed, "the document went from 0 to \(n) characters. " + letterIdle)
    } else {
        add("Letter", .sent, "look at the document: is there an x? " + letterIdle)
    }
    return finish()
}

private func why(_ error: Error) -> String { (error as? Failed)?.why ?? error.localizedDescription }

private func near(_ a: CGPoint, _ b: CGPoint) -> Bool { abs(a.x - b.x) < 2 && abs(a.y - b.y) < 2 }
