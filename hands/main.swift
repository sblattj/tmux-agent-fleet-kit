// Fleet Hands: the one small app of ours that may hold Screen Recording and Accessibility (issue #935, part A1).
// Our code reads no option, environment variable or settings file (AppKit itself reads a few, none of them a rule). Its test button runs only when it is pressed.
import AppKit

// said first, before anything opens: a test waits for it, by then every library is loaded
FileHandle.standardOutput.write(Data("Fleet Hands runs\n".utf8))

let app = NSApplication.shared
let appWindow = MainActor.assumeIsolated { AppWindow() }
app.delegate = appWindow
app.setActivationPolicy(.accessory)
app.run()
