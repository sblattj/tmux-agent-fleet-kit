// The real app, opened again while it runs (#1013): one process, one window, back from minimized.
//
// It opens windows and takes the focus, so it runs only where CI is set (the ui-release dry run), on macOS and
// Windows. Linux runners have no screen.
#![cfg(any(target_os = "macos", windows))]

use std::process::{Child, Command, Stdio};
use std::time::{Duration, Instant};

const LIMIT: Duration = Duration::from_secs(40);

/// The running copy, ended when the test ends either way.
struct Running(Child);

impl Drop for Running {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

fn app(env: &[(&str, &str)]) -> Running {
    let mut c = Command::new(env!("CARGO_BIN_EXE_fleet-ui"));
    c.env("FLEET_UI_NOTIFY", "0").envs(env.iter().copied()).stdin(Stdio::null());
    Running(c.spawn().expect("the app starts"))
}

fn wait_for(what: &str, mut ready: impl FnMut() -> bool) {
    let started = Instant::now();
    while !ready() {
        assert!(started.elapsed() < LIMIT, "FAIL: {} (waited {} s)", what, LIMIT.as_secs());
        std::thread::sleep(Duration::from_millis(200));
    }
    println!("ok: {}", what);
}

/// Opens the app again and waits until only the first copy is left.
fn open_again(env: &[(&str, &str)]) {
    let mut second = app(env);
    wait_for("the second copy ends", || second.0.try_wait().expect("its state").is_some());
    wait_for("one process is left", || screen::processes() == 1);
}

fn minimize(pid: u32) {
    screen::minimize(pid);
    wait_for("the window is minimized", || screen::minimized(pid));
}

fn brought_back(pid: u32) {
    wait_for("the window is back from minimized", || !screen::minimized(pid));
    wait_for("it has the focus", || screen::in_front(pid));
    assert_eq!(screen::windows(pid), 1, "one window");
}

/// Opens the app again with FLEET_UI_BACKGROUND=1; the minimized window must stay as it is.
fn quiet_start_changes_nothing(pid: u32) {
    minimize(pid);
    open_again(&[("FLEET_UI_BACKGROUND", "1")]);
    let started = Instant::now();
    while started.elapsed() < Duration::from_secs(3) {
        assert!(screen::minimized(pid), "a background start brought the window back");
        std::thread::sleep(Duration::from_millis(200));
    }
    println!("ok: a background start leaves the window minimized");
}

/// A copy with its own hub address runs beside the app.
fn other_hub_runs_beside(first: &mut Running) {
    let mut other = app(&[("FLEET_UI_HUB_URL", "http://127.0.0.1:9/?t=other")]);
    wait_for("the copy with a hub address shows its window", || screen::windows(other.0.id()) == 1);
    assert!(other.0.try_wait().unwrap().is_none() && first.0.try_wait().unwrap().is_none(), "both run");
    assert_eq!(screen::processes(), 2);
    println!("ok: a copy with its own hub address runs beside the app");
}

fn may_open_windows() -> bool {
    let ci = std::env::var_os("CI").is_some();
    if !ci {
        println!("skipped: it opens windows and takes the focus; set CI=1 to run it");
    }
    ci
}

#[cfg(windows)]
#[test]
fn opening_it_again_brings_the_window_back() {
    if !may_open_windows() {
        return;
    }
    let mut first = app(&[]);
    let pid = first.0.id();
    wait_for("the app shows one window", || screen::windows(pid) == 1);
    minimize(pid);
    open_again(&[]);
    brought_back(pid);
    quiet_start_changes_nothing(pid);
    other_hub_runs_beside(&mut first);
}

#[cfg(target_os = "macos")]
#[test]
fn opening_it_again_brings_the_window_back() {
    if !may_open_windows() {
        return;
    }
    let kit = kit::Kit::new();
    let root = kit.dir.to_str().unwrap();
    let env = [("FLEET_KIT_ROOT", root)];

    // no hub: the error page, and a second start tries again
    let mut first = app(&env);
    let pid = first.0.id();
    wait_for("the app shows one window", || screen::windows(pid) == 1);
    wait_for("the hub did not start", || kit.calls("serve") == 1);
    std::thread::sleep(Duration::from_secs(2));
    minimize(pid);
    kit.hub("one", false);
    open_again(&env);
    brought_back(pid);

    // it is building the page now: one more start changes nothing about that
    wait_for("the page is being built", || kit.calls("build") == 1);
    minimize(pid);
    open_again(&env);
    brought_back(pid);
    kit.built();
    wait_for("the hub's page opens", || kit.opened("one") == 1);
    assert_eq!((kit.calls("build"), kit.calls("serve")), (1, 1), "one build, and no second hub");

    // the same hub: the page is not loaded again
    minimize(pid);
    let asked = kit.calls("url");
    open_again(&env);
    brought_back(pid);
    wait_for("it looks at the hub", || kit.calls("url") > asked);
    std::thread::sleep(Duration::from_secs(2));
    assert_eq!(kit.opened("one"), 1, "the page was loaded again");

    // a hub that was restarted: its page opens
    kit.hub("two", true);
    open_again(&env);
    wait_for("the restarted hub's page opens", || kit.opened("two") == 1);

    quiet_start_changes_nothing(pid);
    other_hub_runs_beside(&mut first);
    drop(first);
    opening_the_bundle_again(&kit);
}

/// What the Dock and the Finder do: macOS starts no second process, it tells the running app.
#[cfg(target_os = "macos")]
fn opening_the_bundle_again(kit: &kit::Kit) {
    wait_for("the first app is gone", || screen::processes() == 0);
    let bundle = kit.dir.join("Opens Once.app");
    std::fs::create_dir_all(bundle.join("Contents/MacOS")).unwrap();
    std::fs::copy(env!("CARGO_BIN_EXE_fleet-ui"), bundle.join("Contents/MacOS/fleet-ui")).unwrap();
    std::fs::write(
        bundle.join("Contents/Info.plist"),
        r#"<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict><key>CFBundleExecutable</key><string>fleet-ui</string><key>CFBundleIdentifier</key>
<string>dev.fleetkit.ui.opensonce</string><key>CFBundlePackageType</key><string>APPL</string></dict></plist>"#,
    )
    .unwrap();
    let open = |more: &[&str]| {
        let mut c = Command::new("open");
        c.args(more).args(["--env", &format!("FLEET_KIT_ROOT={}", kit.dir.display()), "--env", "FLEET_UI_NOTIFY=0"]);
        assert!(c.arg(&bundle).status().expect("open").success(), "open");
    };
    open(&[]);
    wait_for("the bundle runs", || screen::processes() == 1);
    let _ended = screen::EndAll;
    let pid = screen::only_pid();
    wait_for("its window shows", || screen::windows(pid) == 1);
    wait_for("it opened the hub's page", || kit.opened("two") == 2);

    minimize(pid);
    open(&[]);
    brought_back(pid);
    assert_eq!(screen::only_pid(), pid, "the same process");

    // a hub that was restarted: its page opens here too
    kit.hub("three", true);
    open(&[]);
    wait_for("the restarted hub's page opens from the Dock", || kit.opened("three") == 1);

    // `open -g`: the window may come back, the focus stays where it is
    minimize(pid);
    screen::finder_in_front();
    wait_for("another app has the focus", || !screen::in_front(pid));
    open(&["-g"]);
    let started = Instant::now();
    while started.elapsed() < Duration::from_secs(3) {
        assert!(!screen::in_front(pid), "open -g took the focus");
        std::thread::sleep(Duration::from_millis(200));
    }
    println!("ok: open -g leaves the focus alone");
}

/// A made-up kit, and a hub that answers every request with an empty page.
#[cfg(target_os = "macos")]
mod kit {
    use std::io::{Read, Write};
    use std::path::PathBuf;
    use std::sync::{Arc, Mutex};

    const FLEET_UI: &str = r#"import os, sys, time
at = lambda n: os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), n)
with open(at("calls"), "a") as f:
    f.write(sys.argv[1] + "\n")
if sys.argv[1] == "url" and os.path.exists(at("hub")):
    print(open(at("hub")).read())
elif sys.argv[1] == "build":
    for _ in range(600):
        if os.path.exists(at("built")):
            sys.exit(0)
        time.sleep(0.1)
    sys.exit(1)
else:
    sys.exit(1)
"#;

    pub struct Kit {
        pub dir: PathBuf,
        port: u16,
        asked: Arc<Mutex<String>>,
    }

    impl Kit {
        pub fn new() -> Kit {
            let dir = std::env::temp_dir().join(format!("fleet-ui-opens-once-{}", std::process::id()));
            std::fs::create_dir_all(dir.join("lib")).unwrap();
            std::fs::write(dir.join("lib/fleet_ui.py"), FLEET_UI).unwrap();
            std::fs::write(dir.join("lib/fleet_app.py"), "print('[]')\n").unwrap();
            let hub = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
            let port = hub.local_addr().unwrap().port();
            let asked = Arc::new(Mutex::new(String::new()));
            let log = asked.clone();
            std::thread::spawn(move || {
                for mut c in hub.incoming().flatten() {
                    let mut head = [0u8; 2048];
                    let n = c.read(&mut head).unwrap_or(0);
                    let line = String::from_utf8_lossy(&head[..n]).lines().next().unwrap_or("").to_string();
                    log.lock().unwrap().push_str(&format!("{}\n", line));
                    let _ = c.write_all(
                        b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: 9\r\nConnection: close\r\n\r\n<p>hub</p",
                    );
                }
            });
            Kit { dir, port, asked }
        }

        pub fn hub(&self, token: &str, built: bool) {
            let json = format!(r#"{{"url": "http://127.0.0.1:{}/?t={}", "client": {}}}"#, self.port, token, built);
            std::fs::write(self.dir.join("new"), json).unwrap();
            std::fs::rename(self.dir.join("new"), self.dir.join("hub")).unwrap();
        }

        pub fn built(&self) {
            self.hub("one", true);
            std::fs::write(self.dir.join("built"), "").unwrap();
        }

        pub fn calls(&self, verb: &str) -> usize {
            let all = std::fs::read_to_string(self.dir.join("calls")).unwrap_or_default();
            all.lines().filter(|l| *l == verb).count()
        }

        pub fn opened(&self, token: &str) -> usize {
            let want = format!("GET /app/?t={} ", token);
            self.asked.lock().unwrap().lines().filter(|l| l.starts_with(&want)).count()
        }
    }

    impl Drop for Kit {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.dir);
        }
    }
}

#[cfg(target_os = "macos")]
mod screen {
    use std::process::Command;

    /// Asks System Events about one process; "" when it can't answer.
    fn ask(pid: u32, what: &str) -> String {
        let of = format!("(first process whose unix id is {})", pid);
        let script = format!("tell application \"System Events\" to {}", what.replace("APP", &of));
        let out = Command::new("osascript").args(["-e", &script]).output().expect("osascript");
        if !out.status.success() {
            eprintln!("osascript: {}", String::from_utf8_lossy(&out.stderr).trim());
        }
        String::from_utf8_lossy(&out.stdout).trim().to_string()
    }

    fn pids() -> Vec<u32> {
        let out = Command::new("pgrep").args(["-x", "fleet-ui"]).output().expect("pgrep");
        String::from_utf8_lossy(&out.stdout).lines().filter_map(|l| l.trim().parse().ok()).collect()
    }

    pub fn processes() -> usize {
        pids().len()
    }

    pub fn only_pid() -> u32 {
        let all = pids();
        assert_eq!(all.len(), 1, "one process");
        all[0]
    }

    /// Ends every copy when the test ends either way: `open` gives no child to end.
    pub struct EndAll;

    impl Drop for EndAll {
        fn drop(&mut self) {
            for pid in pids() {
                let _ = Command::new("kill").arg(pid.to_string()).status();
            }
        }
    }

    pub fn finder_in_front() {
        ask(0, "set frontmost of process \"Finder\" to true");
    }

    pub fn windows(pid: u32) -> usize {
        ask(pid, "count windows of APP").parse().unwrap_or(0)
    }

    pub fn minimize(pid: u32) {
        ask(pid, "set value of attribute \"AXMinimized\" of window 1 of APP to true");
    }

    pub fn minimized(pid: u32) -> bool {
        ask(pid, "get value of attribute \"AXMinimized\" of window 1 of APP") == "true"
    }

    pub fn in_front(pid: u32) -> bool {
        ask(pid, "get frontmost of APP") == "true"
    }
}

#[cfg(windows)]
mod screen {
    use std::process::Command;
    use windows::core::BOOL;
    use windows::Win32::Foundation::{HWND, LPARAM};
    use windows::Win32::UI::WindowsAndMessaging::{
        EnumWindows, GetForegroundWindow, GetWindowTextW, GetWindowThreadProcessId, IsIconic, IsWindowVisible,
        ShowWindowAsync, SW_MINIMIZE,
    };

    /// The visible windows titled "Fleet UI" of one process.
    fn list(pid: u32) -> Vec<HWND> {
        unsafe extern "system" fn each(w: HWND, found: LPARAM) -> BOOL {
            unsafe { (*(found.0 as *mut Vec<HWND>)).push(w) };
            true.into()
        }
        let mut all: Vec<HWND> = Vec::new();
        unsafe { EnumWindows(Some(each), LPARAM(&mut all as *mut _ as isize)) }.expect("the windows");
        all.retain(|w| {
            let (mut owner, mut title) = (0, [0u16; 64]);
            let n = unsafe {
                GetWindowThreadProcessId(*w, Some(&mut owner));
                GetWindowTextW(*w, &mut title)
            };
            owner == pid && unsafe { IsWindowVisible(*w) }.as_bool() && String::from_utf16_lossy(&title[..n as usize]) == "Fleet UI"
        });
        all
    }

    pub fn processes() -> usize {
        let out = Command::new("tasklist").args(["/FI", "IMAGENAME eq fleet-ui.exe", "/FO", "CSV", "/NH"]).output();
        String::from_utf8_lossy(&out.expect("tasklist").stdout).matches("fleet-ui.exe").count()
    }

    pub fn windows(pid: u32) -> usize {
        list(pid).len()
    }

    /// The way the Windows setup does it: from outside the app.
    pub fn minimize(pid: u32) {
        let _ = unsafe { ShowWindowAsync(list(pid)[0], SW_MINIMIZE) };
    }

    pub fn minimized(pid: u32) -> bool {
        list(pid).first().is_some_and(|w| unsafe { IsIconic(*w) }.as_bool())
    }

    pub fn in_front(pid: u32) -> bool {
        list(pid).contains(&unsafe { GetForegroundWindow() })
    }
}
