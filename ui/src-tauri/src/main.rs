// Fleet UI: a thin window on the fleet hub's web client (<hub>/app/), with native notifications and a menu.
//
// The app bundles no client code. It asks `lib/fleet_ui.py url --json` where the hub is, starts
// `lib/fleet_ui.py serve` when the hub is not answering, waits up to 10 s for it, then points its one window at
// <origin>/app/?t=<token>. The bundled page (loader/index.html) only says "Starting the fleet hub..." until then,
// and shows the error when the hub never answers. The window navigates to the hub instead of loading the client
// from tauri:// because the hub refuses cross-origin POSTs (see docs/ui/fleet-ui-spec.md).
//
// What Fleet Desk (the retired app/desk-ui) did lives here too, still through `fleet app` verbs
// (lib/fleet_app.py), so every app action has a pane command (Q698):
//   - native notifications from `fleet app notify --json` every 20 s (deduped in the fleet state dir, so a restart
//     or a second front end never fires the same call or lesson twice). FLEET_UI_NOTIFY=0 turns the loop off.
//   - FLEET_UI_BACKGROUND=1 (macOS, with `open -g`) opens the app without taking the focus.
//   - one copy at a time (#1013): opening the app again brings the running window back and opens the hub again if it
//     is gone or never came up (second.rs). A copy with $FLEET_UI_HUB_URL set runs beside it.
//   - the View menu: Cmd/Ctrl+0 opens <hub>/app/ with a fresh token, Cmd/Ctrl+1..9 forward to the web client's own
//     tab shortcuts (a native accelerator takes the keystroke before the page sees it, see tab_key_js), Cmd+R
//     reloads.
//   - the Desks menu: the legacy desk pages `fleet app urls --json` lists (Decisions and Route; Learn, Lesson and Watch
//     only on a fleet that still runs those desks) on Cmd/Ctrl+Alt+<key> (Cmd+Shift+3/4/5 are the macOS screenshot
//     keys), on Windows Ctrl+Shift+<key> (Ctrl+Alt is AltGr).
// No tauri command (IPC handler): the hub page is remote and gets no IPC, and the loader page needs none.
//
// Windows (#922): the kit and its hub live in Linux under WSL, so every kit command runs through
// `wsl.exe [-d DISTRO] --exec bash -lc 'exec fleet "$@"' fleet <verb> ...` (a login shell: bootstrap.sh puts
// ~/.local/bin on the login PATH). The distro is $FLEET_WSL_DISTRO, else Ubuntu (what install/windows/bootstrap.ps1
// installs) when `wsl.exe -l -q` lists it, else WSL's default one. Before it starts the hub the app probes once
// (`wsl.exe -l -q`, then `command -v fleet` in that distro) and, with no Linux or no kit there, shows how to set
// WSL up at once instead of waiting. A cold WSL 2 distro boots first, so the hub gets 60 s instead of 10. The hub
// is started through a wsl.exe child that the app never kills: it stays up when the window closes (seen on WSL 1;
// whether WSL 2 stops an idle distro under it is unchecked). Windows support is unproven until a real Windows 11 PC
// with WSL 2 runs it (docs/ui/windows.md).
//
// Any OS: $FLEET_UI_HUB_URL (a hub URL with its ?t= token, e.g. a tunnel to a fleet on another machine) is used
// as given, and the app starts no hub. When `fleet ui url --json` says the page is not built (`client: false`), the
// app runs `fleet ui build --client` once before it opens the hub.
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod fit;
mod second;

use second::{Hub, Page};
use serde::Deserialize;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, Instant};
use tauri::menu::{Menu, MenuItem, PredefinedMenuItem, Submenu};
use tauri::{AppHandle, Manager, PhysicalPosition, PhysicalSize, Url, WebviewWindow};
use tauri_plugin_notification::NotificationExt;

#[cfg_attr(windows, allow(dead_code))] // Windows runs the kit through wsl.exe
const PATH: &str = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin";
const WAIT_LOCAL: Duration = Duration::from_secs(10);
// A cold WSL 2 distro has to boot before the hub can start.
const WAIT_WSL: Duration = Duration::from_secs(60);
// `fleet ui build --client` (bun install + vite build) on a first run.
const BUILD_WAIT: Duration = Duration::from_secs(600);
const STEP: Duration = Duration::from_millis(250);
const POLL: Duration = Duration::from_secs(20);

#[derive(Deserialize, Debug)]
struct HubUrl {
    url: String,
    /// `fleet ui url --json` says whether ui/dist holds the page; an older kit says nothing: assume it is built.
    #[serde(default = "built")]
    client: bool,
    /// The page works but was built from an older kit (#1009); an older kit says nothing.
    #[serde(default, rename = "clientOld")]
    client_old: bool,
}

fn built() -> bool {
    true
}

/// How the app reaches the hub.
#[derive(Debug, PartialEq, Clone)]
enum Start {
    /// $FLEET_UI_HUB_URL: a hub somewhere else (a tunnel), used as given; the app starts nothing.
    Address(String),
    /// Windows: the kit and the hub are inside WSL.
    Wsl,
    /// macOS and Linux: the kit on this machine.
    Local,
}

/// A given address wins on every OS; else Windows goes through WSL.
fn start_plan(windows: bool, address: Option<&str>) -> Start {
    match address.map(str::trim).filter(|a| !a.is_empty()) {
        Some(a) => Start::Address(a.to_string()),
        None if windows => Start::Wsl,
        None => Start::Local,
    }
}

fn plan() -> &'static Start {
    static PLAN: OnceLock<Start> = OnceLock::new();
    PLAN.get_or_init(|| start_plan(cfg!(windows), std::env::var("FLEET_UI_HUB_URL").ok().as_deref()))
}

/// How long the app waits for a hub it started.
fn hub_wait(windows: bool) -> Duration {
    if windows {
        WAIT_WSL
    } else {
        WAIT_LOCAL
    }
}

/// The distro install/windows/bootstrap.ps1 installs by default (its -Distro).
const STARTER_DISTRO: &str = "Ubuntu";
const STARTER_CMD: &str =
    "irm https://raw.githubusercontent.com/sblattj/tmux-agent-fleet-kit/main/install/windows/bootstrap.ps1 | iex";
const LINUX_BOOTSTRAP_CMD: &str =
    "curl -fsSL https://raw.githubusercontent.com/sblattj/tmux-agent-fleet-kit/main/bootstrap.sh | bash";

/// `wsl.exe -l -q`: one distro name per line. Windows prints UTF-16LE (sometimes with a BOM), or UTF-8 when
/// WSL_UTF8=1 is set; both are read.
fn parse_wsl_list(raw: &[u8]) -> Vec<String> {
    let utf16 = raw.len() >= 2 && raw.len().is_multiple_of(2) && (raw.starts_with(&[0xFF, 0xFE]) || raw[1] == 0);
    let text = if utf16 {
        let units: Vec<u16> = raw.chunks_exact(2).map(|c| u16::from_le_bytes([c[0], c[1]])).collect();
        String::from_utf16_lossy(&units)
    } else {
        String::from_utf8_lossy(raw).into_owned()
    };
    text.lines()
        .map(|l| l.trim_matches(|c: char| c.is_whitespace() || c == '\u{feff}' || c == '\0'))
        .filter(|l| !l.is_empty())
        .map(String::from)
        .collect()
}

/// $FLEET_WSL_DISTRO as given; else Ubuntu (the starter's) when WSL lists it (any case, its listed name); else None,
/// WSL's own default distro.
fn pick_distro(env: Option<&str>, listed: &[String]) -> Option<String> {
    if let Some(d) = env.map(str::trim).filter(|d| !d.is_empty()) {
        return Some(d.to_string());
    }
    listed.iter().find(|d| d.eq_ignore_ascii_case(STARTER_DISTRO)).cloned()
}

/// What the WSL probe found.
#[derive(Debug, PartialEq, Clone)]
enum WslState {
    /// wsl.exe did not run, failed (WSL not installed), or lists no distro.
    NoLinux,
    /// The distro answers but its login shell has no `fleet`. None: WSL's default distro.
    NoFleet(Option<String>),
    Ready,
}

/// listed: `wsl.exe -l -q` parsed, None when it could not run or failed. fleet_found: `command -v fleet` in the
/// distro's login shell exited 0.
#[allow(clippy::ptr_arg)]
fn wsl_state(listed: Option<&Vec<String>>, distro: Option<&str>, fleet_found: bool) -> WslState {
    match listed {
        None => WslState::NoLinux,
        Some(l) if l.is_empty() => WslState::NoLinux,
        _ if !fleet_found => WslState::NoFleet(distro.map(String::from)),
        _ => WslState::Ready,
    }
}

/// The window's title and text for a WSL that is not ready, None when it is.
fn wsl_setup_text(state: &WslState) -> Option<(&'static str, String)> {
    match state {
        WslState::Ready => None,
        WslState::NoLinux => Some((
            "Set up WSL to run the fleet.",
            format!(
                "Fleet UI on Windows runs the fleet in Linux under WSL, and no WSL Linux is set up here.\n\n\
                 Open PowerShell (not as administrator) and run:\n\n    {}\n\n\
                 It installs WSL and Ubuntu (Windows may ask for a restart; the script goes on after you sign in \
                 again), then the fleet kit inside Ubuntu. Then open Fleet UI again.\n\n\
                 By hand instead: wsl --install -d Ubuntu, restart, open Ubuntu and run:\n\n    {}",
                STARTER_CMD, LINUX_BOOTSTRAP_CMD
            ),
        )),
        WslState::NoFleet(d) => {
            let which = match d {
                Some(d) => format!("the WSL distribution {}", d),
                None => "WSL's default distribution".to_string(),
            };
            Some((
                "The fleet kit is not set up in WSL.",
                format!(
                    "Fleet UI looked for the fleet kit in {} and found no `fleet` on its login PATH.\n\n\
                     Set it up from PowerShell with:\n\n    {}\n\n\
                     or inside Linux with:\n\n    {}\n\n\
                     If the kit lives in another distribution, set FLEET_WSL_DISTRO to its name (a Windows user \
                     environment variable), then close Fleet UI and open it again.",
                    which, STARTER_CMD, LINUX_BOOTSTRAP_CMD
                ),
            ))
        }
    }
}

/// Windows: the wsl.exe arguments for one kit verb. The arguments ride as "$@", so nothing in them is read as shell.
fn wsl_args(distro: Option<&str>, verb: &str, args: &[&str]) -> Vec<String> {
    let mut v = distro_args(distro);
    v.extend(["--exec", "bash", "-lc", "exec fleet \"$@\"", "fleet", verb].map(String::from));
    v.extend(args.iter().map(|a| a.to_string()));
    v
}

/// Windows: is `fleet` on the distro's login PATH.
fn wsl_probe_args(distro: Option<&str>) -> Vec<String> {
    let mut v = distro_args(distro);
    v.extend(["--exec", "bash", "-lc", "command -v fleet"].map(String::from));
    v
}

fn distro_args(distro: Option<&str>) -> Vec<String> {
    match distro.map(str::trim).filter(|d| !d.is_empty()) {
        Some(d) => vec!["-d".to_string(), d.to_string()],
        None => Vec::new(),
    }
}

/// Run a command with stdout and stderr piped, killed after `limit`. None when it can't start or runs out of time.
fn run_bounded(mut cmd: Command, limit: Duration) -> Option<std::process::Output> {
    let mut child = cmd.stdin(Stdio::null()).stdout(Stdio::piped()).stderr(Stdio::piped()).spawn().ok()?;
    let started = Instant::now();
    loop {
        match child.try_wait() {
            Ok(Some(_)) => break,
            Ok(None) if started.elapsed() < limit => std::thread::sleep(Duration::from_millis(50)),
            _ => {
                let _ = child.kill();
                let _ = child.wait();
                return None;
            }
        }
    }
    child.wait_with_output().ok()
}

/// Windows: the distro the probe picked, for every later kit command (a new probe on Cmd/Ctrl+0 updates it).
#[cfg(windows)]
fn wsl_distro() -> &'static std::sync::Mutex<Option<String>> {
    static D: OnceLock<std::sync::Mutex<Option<String>>> = OnceLock::new();
    D.get_or_init(|| std::sync::Mutex::new(std::env::var("FLEET_WSL_DISTRO").ok().filter(|d| !d.trim().is_empty())))
}

#[cfg(windows)]
fn wsl_exe(args: &[String]) -> Command {
    use std::os::windows::process::CommandExt;
    const CREATE_NO_WINDOW: u32 = 0x0800_0000;
    let mut c = Command::new("wsl.exe");
    c.args(args).creation_flags(CREATE_NO_WINDOW);
    c
}

/// Windows: list the distros, pick one, ask its login shell for `fleet`. Bounded: 20 s for the list, 60 s for the
/// distro's (maybe cold) first answer.
#[cfg(windows)]
fn wsl_ready() -> Result<(), (&'static str, String)> {
    let listed = run_bounded(wsl_exe(&["-l".into(), "-q".into()]), Duration::from_secs(20))
        .filter(|o| o.status.success())
        .map(|o| parse_wsl_list(&o.stdout));
    let distro = pick_distro(std::env::var("FLEET_WSL_DISTRO").ok().as_deref(), listed.as_deref().unwrap_or(&[]));
    let found = listed.as_ref().is_some_and(|l| !l.is_empty())
        && run_bounded(wsl_exe(&wsl_probe_args(distro.as_deref())), WAIT_WSL).is_some_and(|o| o.status.success());
    if let Ok(mut d) = wsl_distro().lock() {
        *d = distro.clone();
    }
    match wsl_setup_text(&wsl_state(listed.as_ref(), distro.as_deref(), found)) {
        Some(t) => Err(t),
        None => Ok(()),
    }
}

#[cfg(not(windows))]
fn wsl_ready() -> Result<(), (&'static str, String)> {
    Ok(())
}

#[derive(Deserialize, Clone, Debug)]
struct Desk {
    name: String,
    title: String,
    url: Option<String>,
    alive: bool,
    pane: String,
    key: String,
    /// The app shows this desk on its own main screen, not on the page at `url` (#985). Older kits don't say.
    #[serde(default)]
    cmd: bool,
}

#[derive(Deserialize, Clone, Debug)]
struct Note {
    title: String,
    body: String,
}

const NO_KIT: &str = "can't find the fleet kit; set FLEET_KIT_ROOT or put fleet on PATH";
const LOGIN_WAIT: Duration = Duration::from_secs(5);

/// A directory is the kit when it holds lib/fleet_ui.py.
fn is_kit(dir: &Path) -> bool {
    dir.join("lib").join("fleet_ui.py").is_file()
}

/// Where the kit is, first hit wins:
///   1. $FLEET_KIT_ROOT, as given
///   2. the checkout this binary was built from (baked in by build.rs), only if it is still a kit; a release built
///      in CI and launched from Finder has a baked path that does not exist on this machine
///   3. `fleet` on a login-shell PATH, resolved through symlinks: <kit>/bin/fleet -> <kit>
///   4. the path in ~/.config/fleet/kit-root, if that file exists
/// `login_fleet` runs only when 1 and 2 miss: it starts a login shell.
fn resolve_kit_root(
    env: Option<String>,
    baked: &Path,
    login_fleet: &dyn Fn() -> Option<PathBuf>,
    config_file: Option<PathBuf>,
) -> Option<PathBuf> {
    if let Some(e) = env.filter(|e| !e.trim().is_empty()) {
        return Some(PathBuf::from(e));
    }
    if is_kit(baked) {
        return Some(baked.to_path_buf());
    }
    let from_path = login_fleet()
        .and_then(|f| std::fs::canonicalize(f).ok())
        .and_then(|f| f.parent()?.parent().map(Path::to_path_buf))
        .filter(|d| is_kit(d));
    if from_path.is_some() {
        return from_path;
    }
    let text = std::fs::read_to_string(config_file?).ok()?;
    let line = text.lines().next()?.trim();
    let dir = match (line.strip_prefix("~/"), home()) {
        (Some(rest), Some(h)) => h.join(rest),
        _ => PathBuf::from(line),
    };
    Some(dir).filter(|d| is_kit(d))
}

fn home() -> Option<PathBuf> {
    std::env::var_os("HOME").or_else(|| std::env::var_os("USERPROFILE")).map(PathBuf::from)
}

/// `$SHELL -lc 'command -v fleet'`: an app started from Finder or the Dock does not get the PATH a terminal has.
/// Bounded: a login shell that hangs is killed after 5 s.
fn login_shell_fleet() -> Option<PathBuf> {
    let shell = std::env::var("SHELL").ok().filter(|s| !s.is_empty()).unwrap_or_else(|| "/bin/sh".into());
    let mut cmd = Command::new(shell);
    cmd.args(["-lc", "command -v fleet"]);
    let out = run_bounded(cmd, LOGIN_WAIT)?;
    let line = String::from_utf8_lossy(&out.stdout).lines().last()?.trim().to_string();
    Some(PathBuf::from(line)).filter(|p| p.is_absolute())
}

/// The kit root once it was looked up; Some(None) is a miss, forgotten when the hub is opened again.
static KIT_ROOT: Mutex<Option<Option<&'static Path>>> = Mutex::new(None);

/// Look for the kit again if it was not there: the error page says to set it up and open Fleet UI again.
fn forget_missing_kit() {
    let mut root = KIT_ROOT.lock().unwrap_or_else(|e| e.into_inner());
    if *root == Some(None) {
        *root = None;
    }
}

/// The kit root, looked up once (step 3 starts a shell).
fn kit_root() -> Result<&'static Path, String> {
    if cfg!(windows) {
        return Ok(Path::new("")); // the kit is in WSL: `fleet` finds its own root there
    }
    KIT_ROOT
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .get_or_insert_with(|| {
            resolve_kit_root(
                std::env::var("FLEET_KIT_ROOT").ok(),
                Path::new(env!("FLEET_KIT_ROOT_BUILD")),
                &login_shell_fleet,
                home().map(|h| h.join(".config").join("fleet").join("kit-root")),
            )
            .map(|p| &*Box::leak(p.into_boxed_path()))
        })
        .ok_or_else(|| NO_KIT.to_string())
}

fn script(name: &str) -> PathBuf {
    match kit_root() {
        Ok(root) => root.join("lib").join(name),
        Err(_) => PathBuf::from(name),
    }
}

/// What starts the hub, for error text.
fn serve_label() -> String {
    if cfg!(windows) {
        "fleet ui serve, inside WSL".to_string()
    } else {
        format!("python3 {} serve", script("fleet_ui.py").display())
    }
}

/// Windows: the same kit command, inside WSL.
#[cfg(windows)]
fn kit_cmd(name: &str, args: &[&str]) -> Result<Command, String> {
    let distro = wsl_distro().lock().ok().and_then(|d| d.clone());
    let verb = if name == "fleet_app.py" { "app" } else { "ui" };
    Ok(wsl_exe(&wsl_args(distro.as_deref(), verb, args)))
}

/// Keep the caller environment so the kit command applies the same guard as the CLI.
#[cfg(not(windows))]
fn kit_cmd(name: &str, args: &[&str]) -> Result<Command, String> {
    let root = kit_root()?;
    let path = match std::env::var("PATH") {
        Ok(p) if !p.is_empty() => format!("{}:{}", PATH, p),
        _ => PATH.to_string(),
    };
    let mut c = Command::new("python3");
    c.arg(root.join("lib").join(name)).args(args).env("PATH", path);
    Ok(c)
}

/// One `fleet ui` verb (lib/fleet_ui.py): `url` or `serve`.
fn fleet_ui(args: &[&str]) -> Result<Command, String> {
    kit_cmd("fleet_ui.py", args)
}

/// One `fleet app` verb (lib/fleet_app.py) and its stdout.
fn fleet_app(args: &[&str]) -> Result<String, String> {
    let out = kit_cmd("fleet_app.py", args)?
        .stdin(Stdio::null())
        .output()
        .map_err(|e| format!("can't run fleet app: {}", e))?;
    if out.status.success() {
        Ok(String::from_utf8_lossy(&out.stdout).into_owned())
    } else {
        Err(format!("fleet app {} failed: {}", args.join(" "), String::from_utf8_lossy(&out.stderr).trim()))
    }
}

/// The hub URL (with ?t=TOKEN) and whether its page is built, when the hub answers, else None.
fn hub_url() -> Option<HubUrl> {
    let out = fleet_ui(&["url", "--json"]).ok()?.stdin(Stdio::null()).stderr(Stdio::null()).output().ok()?;
    if !out.status.success() {
        return None;
    }
    serde_json::from_slice(&out.stdout).ok()
}

/// http://127.0.0.1:P/?t=TOKEN -> http://127.0.0.1:P/app/?t=TOKEN
fn app_url(hub: &str) -> Result<Url, String> {
    let mut u = Url::parse(hub).map_err(|e| format!("bad hub url: {}", e))?;
    let token = u
        .query_pairs()
        .find(|(k, _)| k == "t")
        .map(|(_, v)| v.into_owned())
        .ok_or("the hub url carries no token")?;
    u.set_path("/app/");
    u.set_fragment(None);
    u.query_pairs_mut().clear().append_pair("t", &token);
    Ok(u)
}

/// Find the hub, start it when it is not answering, and wait for it.
fn find_or_start() -> Result<HubUrl, String> {
    if let Some(u) = hub_url() {
        return Ok(u);
    }
    let wait = hub_wait(cfg!(windows));
    // On Windows this child is wsl.exe; the app never kills it, so the hub (and its distro) stays up after the
    // window closes.
    let mut child = fleet_ui(&["serve"])?
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|e| format!("can't run {}: {}", serve_label(), e))?;
    let started = Instant::now();
    while started.elapsed() < wait {
        if let Ok(Some(status)) = child.try_wait() {
            let at = if cfg!(windows) { "in Ubuntu (WSL)" } else { "in a terminal" };
            return Err(format!("`fleet ui serve` exited early ({}); run it {} to see why", status, at));
        }
        if let Some(u) = hub_url() {
            // The hub keeps running after the window closes; reap it if it ever exits.
            std::thread::spawn(move || {
                let _ = child.wait();
            });
            return Ok(u);
        }
        std::thread::sleep(STEP);
    }
    Err(format!("no answer from the hub after {} s ({})", wait.as_secs(), serve_label()))
}

/// The hub has no page to serve yet (a new Linux or WSL setup): `fleet ui build --client`, once, bounded.
fn build_client() -> Result<(), String> {
    let out = run_bounded(fleet_ui(&["build", "--client"])?, BUILD_WAIT)
        .ok_or_else(|| format!("`fleet ui build --client` did not finish within {} s", BUILD_WAIT.as_secs()))?;
    if out.status.success() {
        return Ok(());
    }
    Err(build_error(cfg!(windows), &out.status.to_string(), &String::from_utf8_lossy(&out.stderr)))
}

/// What the window says about a failed page build. The kit looks for bun itself (find_bun in lib/fleet_ui.py); when
/// there is none its line already says what to run (NO_BUN there), so only that is shown (#1020).
fn build_error(windows: bool, status: &str, stderr: &str) -> String {
    let at = if windows { "in Ubuntu (WSL)" } else { "in a terminal" };
    if let Some(no_bun) = stderr.lines().find(|l| l.starts_with("FAIL bun was not found")) {
        return format!(
            "{}\n\nThen open Fleet UI again.\n\nIf you already have bun, run this {} instead:\nfleet ui build --client",
            no_bun.trim_start_matches("FAIL ").replace("in a terminal: ", &format!("{}:\n", at)), // a command on its own line
            at
        );
    }
    let tail: Vec<&str> = stderr.lines().rev().take(6).collect();
    let tail = tail.into_iter().rev().collect::<Vec<_>>().join("\n");
    format!("`fleet ui build --client` failed ({}); run it {} to see why.\n{}", status, at, tail)
}

/// The loader page's one status line ("Starting the fleet hub..." until then).
fn show_status(app: &AppHandle, text: &str) {
    if let Some(w) = app.get_webview_window("main") {
        let t = serde_json::to_string(text).unwrap_or_else(|_| "\"\"".into());
        let _ = w.eval(format!("window.fleetUiStatus && window.fleetUiStatus({})", t));
    }
}

fn show_error(app: &AppHandle, title: &str, text: &str) {
    if let Some(w) = app.get_webview_window("main") {
        let js = |t: &str| serde_json::to_string(t).unwrap_or_else(|_| "\"error\"".into());
        let _ = w.eval(&format!("window.fleetUiError && window.fleetUiError({}, {})", js(text), js(title)));
    }
}

fn navigate(app: &AppHandle, url: Url) -> Result<(), String> {
    let w = app.get_webview_window("main").ok_or("no main window")?;
    w.navigate(url).map_err(|e| e.to_string())?;
    w.show().ok();
    Ok(())
}

/// What the window shows now, for a second start (#1013).
static PAGE: Mutex<Page> = Mutex::new(Page::Opening);

fn page() -> std::sync::MutexGuard<'static, Page> {
    PAGE.lock().unwrap_or_else(|e| e.into_inner())
}

/// Point the window at <hub>/app/, read fresh each time (a restarted hub has a new token). Off the main thread:
/// starting the hub can take seconds.
fn open_hub(app: AppHandle) {
    std::thread::spawn(move || load_hub(&app));
}

fn load_hub(app: &AppHandle) {
    *page() = Page::Opening;
    show_status(app, "Starting the fleet hub...");
    let shown = match load_page(app) {
        Ok(url) => Page::Open(url.into()),
        Err((title, text)) => {
            eprintln!("fleet ui: {} {}", title, text);
            show_error(app, title, &text);
            Page::Failed
        }
    };
    let local = shown != Page::Failed && !matches!(plan(), Start::Address(_));
    *page() = shown;
    if local {
        after_hub(app);
    }
}

/// Find, start and show the hub; on failure the error page's title and text.
fn load_page(app: &AppHandle) -> Result<Url, (&'static str, String)> {
    let show = |url: Url| navigate(app, url.clone()).map(|()| url);
    if let Start::Address(a) = plan() {
        return app_url(a).and_then(show).map_err(|e| ("FLEET_UI_HUB_URL is not a hub URL.", e));
    }
    forget_missing_kit();
    if kit_root().is_err() {
        let text = format!("{} (or write the kit path into ~/.config/fleet/kit-root)", NO_KIT);
        return Err(("Can't find the fleet kit.", text));
    }
    if *plan() == Start::Wsl {
        show_status(app, "Looking for the fleet in WSL...");
        wsl_ready()?;
        show_status(app, "Starting the fleet hub...");
    }
    let hub = || {
        let no_hub = |e| ("The fleet hub did not answer.", e);
        let hub = find_or_start().map_err(no_hub)?;
        if !hub.client {
            show_status(app, "Building the fleet page (first run, can take a few minutes)...");
            build_client().map_err(|e| ("The fleet page could not be built.", e))?;
        } else if hub.client_old {
            show_status(app, "Updating the fleet page (can take a few minutes)...");
            if let Err(e) = build_client() {
                eprintln!("fleet ui: {}", e);
                show_status(app, "Could not update the fleet page, so the old one opens. To try again: fleet ui build --client");
                std::thread::sleep(Duration::from_secs(4));
            }
        }
        app_url(&hub.url).and_then(show).map_err(no_hub)
    };
    hub()
}

/// The app was opened while this copy runs (#1013): the plugin has ended the other one.
fn on_second_start(app: &AppHandle, args: &[String]) {
    let answer = page().second_start(args);
    if answer.front {
        bring_back(app);
    }
    again(app, answer.hub);
}

/// macOS: the app was opened from the Dock, the Finder or with `open` while it runs. No second copy starts,
/// and macOS brings the window back itself; the hub is left to do.
#[cfg(target_os = "macos")]
fn on_reopen(app: &AppHandle) {
    let hub = page().reopened(matches!(plan(), Start::Address(_)));
    again(app, hub);
}

fn bring_back(app: &AppHandle) {
    // No window yet: this copy is about to show it. In this order: on Windows a minimized window takes no focus.
    let Some(w) = app.get_webview_window("main") else { return };
    if let Err(e) = w.unminimize().and_then(|()| w.show()).and_then(|()| w.set_focus()) {
        eprintln!("fleet ui: could not bring the window to the front: {}", e);
    }
}

fn again(app: &AppHandle, hub: Hub) {
    match hub {
        Hub::Leave => {}
        Hub::Open => open_hub(app.clone()),
        Hub::Check(shown) => {
            let app = app.clone();
            std::thread::spawn(move || check_hub(&app, shown));
        }
    }
}

/// The window shows the hub that was at `shown`. Open it again when that hub is gone (a closed WSL, a restart: its
/// token is new then); else leave the page alone, with what is half typed in it.
fn check_hub(app: &AppHandle, shown: String) {
    let now = find_or_start().and_then(|hub| app_url(&hub.url));
    if matches!(&now, Ok(url) if url.as_str() != shown) {
        return load_hub(app);
    }
    if let Err(e) = now {
        eprintln!("fleet ui: {}", e); // the page itself says the hub is away; the next start tries again
    }
    let mut page = page();
    if *page == Page::Opening {
        *page = Page::Open(shown);
    }
}

/// FLEET_UI_BACKGROUND=1 stays in this process, and a running copy sees only the arguments: start again with the
/// argument that says it. Returns when that is not needed or did not work.
fn say_quiet() {
    let args: Vec<String> = std::env::args_os().map(|a| a.to_string_lossy().into_owned()).collect();
    if !second::must_say_quiet(in_background(std::env::var("FLEET_UI_BACKGROUND").ok().as_deref()), &args) {
        return;
    }
    let Ok(exe) = std::env::current_exe() else { return };
    let mut again = Command::new(exe);
    again.args(std::env::args_os().skip(1)).arg(second::QUIET_ARG);
    #[cfg(unix)]
    let failed = std::os::unix::process::CommandExt::exec(&mut again); // the same process goes on
    #[cfg(not(unix))]
    let failed = match again.spawn() {
        Ok(_) => std::process::exit(0),
        Err(e) => e,
    };
    eprintln!("fleet ui: FLEET_UI_BACKGROUND=1 could not be passed on: {}", failed);
}

/// Windows: the Desks menu and the notify loop wait for the hub, so a missing or cold WSL never holds up the
/// window (each is a wsl.exe call). Once per run.
fn after_hub(app: &AppHandle) {
    static ONCE: std::sync::atomic::AtomicBool = std::sync::atomic::AtomicBool::new(false);
    if !cfg!(windows) || ONCE.swap(true, std::sync::atomic::Ordering::SeqCst) {
        return;
    }
    if let Some(desks) = app.menu().and_then(|m| m.get("desks")).and_then(|k| k.as_submenu().cloned()) {
        let listed = desk_list(false).unwrap_or_default();
        let _ = DESK_KEYS.set(listed.iter().map(|d| (d.key.clone(), d.name.clone())).collect());
        for d in listed {
            let accel = desk_accel(cfg!(windows), &d.key);
            if let Ok(item) = MenuItem::with_id(app, format!("desk:{}", d.name), &d.title, true, Some(accel.as_str())) {
                let _ = desks.append(&item);
            }
        }
    }
    notify_loop(app.clone());
}

fn desk_list(start: bool) -> Result<Vec<Desk>, String> {
    let raw = fleet_app(&[if start { "serve" } else { "urls" }, "--json"])?;
    serde_json::from_str(&raw).map_err(|e| format!("bad fleet app output: {}", e))
}

/// Where a Desks menu item goes: the app page (it opens on the main screen) for a `cmd` desk, else the desk's own page.
fn desk_target(d: &Desk) -> Result<Url, String> {
    match (d.alive, d.url.as_deref()) {
        (true, Some(u)) if d.cmd => app_url(u),
        (true, Some(u)) => Url::parse(u).map_err(|e| e.to_string()),
        _ => Err(format!("{} is not running; in the pane: {}", d.title, d.pane)),
    }
}

/// True when the window already shows `target`, whatever its #fragment.
fn same_page(now: &Url, target: &Url) -> bool {
    let (mut a, mut b) = (now.clone(), target.clone());
    a.set_fragment(None);
    b.set_fragment(None);
    a == b
}

/// Show the app page's main screen. A page that is already open only switches tabs, so a half-typed answer stays.
fn show_cmd(app: &AppHandle, target: Url) -> Result<(), String> {
    let w = app.get_webview_window("main").ok_or("no main window")?;
    if !w.url().map(|now| same_page(&now, &target)).unwrap_or(false) {
        return navigate(app, target);
    }
    w.eval(tab_key_js(1, cfg!(target_os = "macos"))).map_err(|e| e.to_string())?;
    w.show().ok();
    Ok(())
}

/// Point the window at one desk (`fleet app serve --json` starts the hub when it is down).
fn open_desk(app: AppHandle, name: String) {
    std::thread::spawn(move || {
        let res = desk_list(true).and_then(|list| {
            let d = list.into_iter().find(|d| d.name == name).ok_or(format!("no desk {}", name))?;
            let target = desk_target(&d)?;
            if d.cmd {
                show_cmd(&app, target)
            } else {
                navigate(&app, target)
            }
        });
        if let Err(e) = res {
            let _ = app.notification().builder().title("Fleet UI").body(&e).show();
        }
    });
}

/// The script that forwards a Cmd/Ctrl+<digit> menu accelerator into the page, so the web client's own tab
/// shortcut runs. Pinned shape (fe-shell relies on it; tests below): a `keydown` KeyboardEvent dispatched on
/// `document` (it bubbles to `window`), `key` "<n>", `code` "Digit<n>", `metaKey` true on macOS else `ctrlKey`
/// true, no other modifier, `bubbles` and `cancelable` true. It is synthetic, so `isTrusted` is false: the page's
/// handler must not check it.
fn tab_key_js(n: u8, mac: bool) -> String {
    format!(
        "document.dispatchEvent(new KeyboardEvent(\"keydown\", {{key: \"{n}\", code: \"Digit{n}\", metaKey: {m}, \
         ctrlKey: {c}, shiftKey: false, altKey: false, bubbles: true, cancelable: true}}))",
        n = n,
        m = mac,
        c = !mac
    )
}

/// A desk's menu shortcut. Windows gets Ctrl+Shift: Ctrl+Alt is AltGr there, which types characters such as # and {
/// on the digit row of many layouts (#983).
fn desk_accel(windows: bool, key: &str) -> String {
    if windows {
        format!("Ctrl+Shift+{}", key)
    } else {
        format!("CmdOrCtrl+Alt+{}", key)
    }
}

/// The (key, name) of each desk in the Desks menu, once after_hub has listed them (Windows).
static DESK_KEYS: OnceLock<Vec<(String, String)>> = OnceLock::new();

/// The menu item id for a key press on Windows, or None when it is not one of our shortcuts. `vk` is the virtual key
/// code: 0x30..0x39 is the digit row on every layout. Ctrl+R is left to the page: a terminal in it needs C-r.
#[cfg_attr(not(windows), allow(dead_code))]
fn shortcut_id(vk: u32, ctrl: bool, shift: bool, alt: bool, desks: &[(String, String)]) -> Option<String> {
    let digit = vk.checked_sub(0x30).filter(|d| *d <= 9)?;
    if !ctrl || alt {
        return None; // Ctrl+Alt is AltGr: the user is typing
    }
    if shift {
        let key = digit.to_string();
        return desks.iter().find(|(k, _)| *k == key).map(|(_, name)| format!("desk:{}", name));
    }
    Some(if digit == 0 { "home".into() } else { format!("tab:{}", digit) })
}

/// Windows: run the menu shortcuts while the page has focus (#983). Tauri matches menu accelerators on the messages
/// its own loop pulls, and with WebView2 focused the keys go to the browser process instead (tauri-apps/wry#451).
/// WebView2 offers each Ctrl or Alt combination to its host first; take ours and leave the rest to the page.
#[cfg(windows)]
fn hook_shortcuts(app: &AppHandle) {
    use webview2_com::AcceleratorKeyPressedEventHandler;
    use webview2_com::Microsoft::Web::WebView2::Win32::{
        COREWEBVIEW2_KEY_EVENT_KIND, COREWEBVIEW2_KEY_EVENT_KIND_KEY_DOWN, COREWEBVIEW2_PHYSICAL_KEY_STATUS,
    };
    use windows::Win32::UI::Input::KeyboardAndMouse::{GetKeyState, VIRTUAL_KEY, VK_CONTROL, VK_MENU, VK_SHIFT};

    let Some(w) = app.get_webview_window("main") else { return };
    let app = app.clone();
    let res = w.with_webview(move |view| {
        let handler = AcceleratorKeyPressedEventHandler::create(Box::new(move |_, args| {
            let Some(args) = args else { return Ok(()) };
            let down = |k: VIRTUAL_KEY| unsafe { GetKeyState(i32::from(k.0)) } < 0;
            let mut kind = COREWEBVIEW2_KEY_EVENT_KIND::default();
            let mut vk = 0u32;
            let mut status = COREWEBVIEW2_PHYSICAL_KEY_STATUS::default();
            unsafe {
                args.KeyEventKind(&mut kind)?;
                args.VirtualKey(&mut vk)?;
                args.PhysicalKeyStatus(&mut status)?;
            }
            if kind != COREWEBVIEW2_KEY_EVENT_KIND_KEY_DOWN {
                return Ok(()); // key up, or Alt without Ctrl (SYSTEM_KEY_DOWN): never ours
            }
            let desks = DESK_KEYS.get().map(Vec::as_slice).unwrap_or_default();
            if let Some(id) = shortcut_id(vk, down(VK_CONTROL), down(VK_SHIFT), down(VK_MENU), desks) {
                unsafe { args.SetHandled(true)? };
                if !status.WasKeyDown.as_bool() {
                    // not a repeat of a held key. Off this callback: the page can't be called from inside it.
                    let app = app.clone();
                    std::thread::spawn(move || on_menu(&app, &id));
                }
            }
            Ok(())
        }));
        let mut token = 0;
        if let Err(e) = unsafe { view.controller().add_AcceleratorKeyPressed(&handler, &mut token) } {
            eprintln!("fleet ui: no menu shortcuts while the page has focus: {}", e);
        }
    });
    if let Err(e) = res {
        eprintln!("fleet ui: no menu shortcuts while the page has focus: {}", e);
    }
}

fn notify_loop(app: AppHandle) {
    if std::env::var("FLEET_UI_NOTIFY").map(|v| v == "0").unwrap_or(false) {
        return;
    }
    std::thread::spawn(move || loop {
        match fleet_app(&["notify", "--json"]) {
            Ok(raw) => {
                let notes: Vec<Note> = serde_json::from_str(&raw).unwrap_or_default();
                for n in notes {
                    let _ = app.notification().builder().title(&n.title).body(&n.body).show();
                }
            }
            Err(e) => eprintln!("{}", e),
        }
        std::thread::sleep(POLL);
    });
}

fn menu(app: &AppHandle) -> tauri::Result<Menu<tauri::Wry>> {
    let app_menu = Submenu::with_items(
        app,
        "Fleet UI",
        true,
        &[
            &PredefinedMenuItem::about(app, Some("About Fleet UI"), None)?,
            &PredefinedMenuItem::separator(app)?,
            &PredefinedMenuItem::hide(app, None)?,
            &PredefinedMenuItem::show_all(app, None)?,
            &PredefinedMenuItem::separator(app)?,
            &PredefinedMenuItem::quit(app, None)?,
        ],
    )?;
    let edit = Submenu::with_items(
        app,
        "Edit",
        true,
        &[
            &PredefinedMenuItem::undo(app, None)?,
            &PredefinedMenuItem::redo(app, None)?,
            &PredefinedMenuItem::separator(app)?,
            &PredefinedMenuItem::cut(app, None)?,
            &PredefinedMenuItem::copy(app, None)?,
            &PredefinedMenuItem::paste(app, None)?,
            &PredefinedMenuItem::select_all(app, None)?,
        ],
    )?;
    let view = Submenu::with_id(app, "view", "View", true)?;
    view.append(&MenuItem::with_id(app, "home", "Fleet UI", true, Some("CmdOrCtrl+0"))?)?;
    view.append(&PredefinedMenuItem::separator(app)?)?;
    for n in 1..=9u8 {
        let accel = format!("CmdOrCtrl+{}", n);
        view.append(&MenuItem::with_id(app, format!("tab:{}", n), format!("Tab {}", n), true, Some(accel.as_str()))?)?;
    }
    view.append(&PredefinedMenuItem::separator(app)?)?;
    view.append(&MenuItem::with_id(app, "reload", "Reload", true, Some("CmdOrCtrl+R"))?)?;
    // The Desks menu is the desk list fleet_app.py prints, so a new desk there shows up here with no Rust change.
    let desks = Submenu::with_id(app, "desks", "Desks", true)?;
    // Windows fills it in after_hub: listing desks is a wsl.exe call.
    let listed = if cfg!(windows) { Vec::new() } else { desk_list(false).unwrap_or_default() };
    for d in listed {
        let accel = desk_accel(cfg!(windows), &d.key);
        desks.append(&MenuItem::with_id(app, format!("desk:{}", d.name), &d.title, true, Some(accel.as_str()))?)?;
    }
    let window = Submenu::with_items(
        app,
        "Window",
        true,
        &[&PredefinedMenuItem::minimize(app, None)?, &PredefinedMenuItem::fullscreen(app, None)?],
    )?;
    Menu::with_items(app, &[&app_menu, &edit, &view, &desks, &window])
}

/// FLEET_UI_BACKGROUND=1 with `open -g`: the app opens behind what you are doing (macOS). Without it the app comes to
/// the front by itself, whatever `open -g` asked for.
fn in_background(v: Option<&str>) -> bool {
    v == Some("1")
}

fn on_menu(app: &AppHandle, id: &str) {
    if id == "home" {
        open_hub(app.clone());
    } else if id == "reload" {
        if let Some(w) = app.get_webview_window("main") {
            let _ = w.eval("location.reload()");
        }
    } else if let Some(n) = id.strip_prefix("tab:").and_then(|n| n.parse::<u8>().ok()) {
        if let Some(w) = app.get_webview_window("main") {
            let _ = w.eval(&tab_key_js(n, cfg!(target_os = "macos")));
        }
    } else if let Some(name) = id.strip_prefix("desk:") {
        open_desk(app.clone(), name.to_string());
    }
}

/// Sizes and places the window for the screen it is on (#1010). It is still hidden (`visible` in tauri.conf.json), so
/// nobody sees it change. Call it once the menu is set: on Windows the menu bar is part of the frame.
fn fit_window(w: &WebviewWindow) -> tauri::Result<()> {
    let Some(screen) = w.current_monitor()?.or(w.primary_monitor()?) else { return Ok(()) };
    let Some(conf) = w.config().app.windows.iter().find(|c| c.label == w.label()) else { return Ok(()) };
    let (outer, inner, free) = (w.outer_size()?, w.inner_size()?, screen.work_area());
    let f = fit::fit(
        fit::Area { x: free.position.x, y: free.position.y, width: free.size.width, height: free.size.height },
        screen.scale_factor(),
        (conf.width, conf.height),
        (conf.min_width.unwrap_or(0.0), conf.min_height.unwrap_or(0.0)),
        (outer.width.saturating_sub(inner.width), outer.height.saturating_sub(inner.height)),
    );
    w.set_min_size(Some(PhysicalSize::new(f.min.0, f.min.1)))?; // first, or it would hold the size up
    w.set_size(PhysicalSize::new(f.inner.0, f.inner.1))?;
    w.set_position(PhysicalPosition::new(f.x, f.y))
}

fn main() {
    say_quiet();
    let mut builder = tauri::Builder::default();
    if second::one_copy(matches!(plan(), Start::Address(_))) {
        // The first plugin, so a second copy ends before it does anything.
        builder = builder.plugin(tauri_plugin_single_instance::init(|app, args, _| on_second_start(app, &args)));
    }
    #[cfg(target_os = "macos")]
    let builder = builder.activate_ignoring_other_apps(!in_background(std::env::var("FLEET_UI_BACKGROUND").ok().as_deref()));
    builder
        .plugin(tauri_plugin_notification::init())
        .setup(|app| {
            let h = app.handle().clone();
            app.set_menu(menu(&h)?)?;
            app.on_menu_event(|app, ev| on_menu(app, ev.id().as_ref()));
            if let Some(w) = app.get_webview_window("main") {
                if let Err(e) = fit_window(&w) {
                    eprintln!("fleet-ui: could not fit the window to the screen: {}", e);
                }
                w.show()?; // also when the fit failed
            }
            #[cfg(windows)]
            hook_shortcuts(&h);
            open_hub(h.clone());
            if !cfg!(windows) {
                notify_loop(h); // Windows: after_hub starts it
            }
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("error while running Fleet UI")
        .run(|_app, _event| {
            #[cfg(target_os = "macos")]
            if let tauri::RunEvent::Reopen { .. } = _event {
                on_reopen(_app);
            }
        });
}

#[cfg(test)]
mod tests {
    use super::{
        app_url, build_error, desk_accel, desk_target, hub_wait, in_background, parse_wsl_list, pick_distro, resolve_kit_root, same_page,
        shortcut_id, start_plan,
        tab_key_js, wsl_args,
        wsl_probe_args, wsl_setup_text, wsl_state, Desk, HubUrl, Note, Start, Url, WslState, NO_KIT, STARTER_DISTRO,
    };
    use std::cell::Cell;
    use std::path::{Path, PathBuf};

    #[test]
    fn background_only_when_asked() {
        assert!(in_background(Some("1")));
        assert!(!in_background(None) && !in_background(Some("")) && !in_background(Some("0")));
    }

    /// A fresh scratch dir per test (no tempfile crate).
    fn scratch(tag: &str) -> PathBuf {
        let d = std::env::temp_dir().join(format!("fleet-ui-kit-{}-{}", tag, std::process::id()));
        let _ = std::fs::remove_dir_all(&d);
        std::fs::create_dir_all(&d).unwrap();
        d
    }

    /// <dir>/lib/fleet_ui.py and <dir>/bin/fleet, so <dir> is a kit.
    fn make_kit(dir: &Path) -> PathBuf {
        std::fs::create_dir_all(dir.join("lib")).unwrap();
        std::fs::create_dir_all(dir.join("bin")).unwrap();
        std::fs::write(dir.join("lib").join("fleet_ui.py"), "").unwrap();
        std::fs::write(dir.join("bin").join("fleet"), "").unwrap();
        dir.canonicalize().unwrap()
    }

    fn none() -> Option<PathBuf> {
        None
    }

    #[test]
    fn kit_env_wins_over_everything() {
        let d = scratch("env");
        let baked = make_kit(&d.join("baked"));
        let calls = Cell::new(0);
        let login = || {
            calls.set(calls.get() + 1);
            None
        };
        let got = resolve_kit_root(Some("/somewhere/kit".into()), &baked, &login, None);
        assert_eq!(got, Some(PathBuf::from("/somewhere/kit")));
        assert_eq!(calls.get(), 0);
        // an empty FLEET_KIT_ROOT counts as unset
        assert_eq!(resolve_kit_root(Some("".into()), &baked, &none, None), Some(baked));
    }

    #[test]
    fn kit_baked_path_only_if_it_exists() {
        let d = scratch("baked");
        let baked = make_kit(&d.join("baked"));
        let calls = Cell::new(0);
        let login = || {
            calls.set(calls.get() + 1);
            None
        };
        assert_eq!(resolve_kit_root(None, &baked, &login, None), Some(baked));
        assert_eq!(calls.get(), 0, "a good baked path never starts a login shell");
        assert_eq!(resolve_kit_root(None, &d.join("ci-runner-checkout"), &none, None), None);
    }

    #[test]
    fn kit_from_fleet_on_the_login_path() {
        let d = scratch("login");
        let kit = make_kit(&d.join("kit"));
        std::fs::create_dir_all(d.join("local-bin")).unwrap();
        let link = d.join("local-bin").join("fleet");
        #[cfg(unix)]
        std::os::unix::fs::symlink(kit.join("bin").join("fleet"), &link).unwrap();
        #[cfg(not(unix))]
        let link = kit.join("bin").join("fleet");
        let cfg = d.join("kit-root");
        std::fs::write(&cfg, d.join("other").display().to_string()).unwrap();
        let login = || Some(link.clone());
        let got = resolve_kit_root(None, &d.join("missing"), &login, Some(cfg));
        assert_eq!(got, Some(kit), "realpath of the symlink, then bin/..");
        // a `fleet` that is not inside a kit falls through
        let stray = d.join("local-bin").join("stray");
        std::fs::write(&stray, "").unwrap();
        assert_eq!(resolve_kit_root(None, &d.join("missing"), &|| Some(stray.clone()), None), None);
    }

    #[test]
    fn kit_from_the_config_file_last() {
        let d = scratch("cfg");
        let kit = make_kit(&d.join("kit"));
        let cfg = d.join("kit-root");
        std::fs::write(&cfg, format!("{}\n", kit.display())).unwrap();
        assert_eq!(resolve_kit_root(None, &d.join("missing"), &none, Some(cfg.clone())), Some(kit));
        // a config file naming a non-kit, or no config file, finds nothing
        std::fs::write(&cfg, d.join("nope").display().to_string()).unwrap();
        assert_eq!(resolve_kit_root(None, &d.join("missing"), &none, Some(cfg)), None);
        assert_eq!(resolve_kit_root(None, &d.join("missing"), &none, Some(d.join("absent"))), None);
    }

    #[test]
    fn no_kit_message() {
        assert_eq!(NO_KIT, "can't find the fleet kit; set FLEET_KIT_ROOT or put fleet on PATH");
    }

    #[test]
    fn app_url_keeps_origin_and_token() {
        let u = app_url("http://127.0.0.1:7343/?t=abc123").unwrap();
        assert_eq!(u.as_str(), "http://127.0.0.1:7343/app/?t=abc123");
    }

    #[test]
    fn app_url_needs_a_token() {
        assert!(app_url("http://127.0.0.1:7343/").is_err());
    }

    fn desk(extra: &str) -> Desk {
        serde_json::from_str(&format!(
            "{{\"name\": \"decisions\", \"title\": \"Decisions\", \"key\": \"1\", \"pane\": \"fleet decisions tui\", \
             \"url\": \"http://127.0.0.1:7343/decide/?t=abc\"{}}}",
            extra
        ))
        .unwrap()
    }

    #[test]
    fn decisions_opens_the_app_page() {
        let d = desk(", \"alive\": true, \"cmd\": true");
        assert_eq!(desk_target(&d).unwrap().as_str(), "http://127.0.0.1:7343/app/?t=abc");
    }

    #[test]
    fn a_desk_without_the_flag_opens_its_own_page() {
        let d = desk(", \"alive\": true");
        assert_eq!(desk_target(&d).unwrap().as_str(), "http://127.0.0.1:7343/decide/?t=abc");
    }

    #[test]
    fn a_desk_that_is_down_names_its_pane_command() {
        let d = desk(", \"alive\": false, \"cmd\": true");
        assert_eq!(desk_target(&d).unwrap_err(), "Decisions is not running; in the pane: fleet decisions tui");
    }

    #[test]
    fn same_page_ignores_only_the_fragment() {
        let u = |s: &str| Url::parse(s).unwrap();
        let app = u("http://127.0.0.1:7343/app/?t=abc");
        assert!(same_page(&u("http://127.0.0.1:7343/app/?t=abc#x"), &app));
        assert!(!same_page(&u("http://127.0.0.1:7343/decide/?t=abc"), &app));
        assert!(!same_page(&u("http://127.0.0.1:7343/app/?t=old"), &app)); // a restarted hub has a new token
        assert!(!same_page(&u("tauri://localhost/"), &app));
    }

    #[test]
    fn tab_key_shape_mac() {
        assert_eq!(
            tab_key_js(3, true),
            "document.dispatchEvent(new KeyboardEvent(\"keydown\", {key: \"3\", code: \"Digit3\", metaKey: true, \
             ctrlKey: false, shiftKey: false, altKey: false, bubbles: true, cancelable: true}))"
        );
    }

    #[test]
    fn tab_key_shape_other() {
        assert_eq!(
            tab_key_js(9, false),
            "document.dispatchEvent(new KeyboardEvent(\"keydown\", {key: \"9\", code: \"Digit9\", metaKey: false, \
             ctrlKey: true, shiftKey: false, altKey: false, bubbles: true, cancelable: true}))"
        );
    }

    #[test]
    fn desk_shortcuts_per_os() {
        assert_eq!(desk_accel(false, "1"), "CmdOrCtrl+Alt+1"); // macOS and Linux
        assert_eq!(desk_accel(true, "1"), "Ctrl+Shift+1");
    }

    #[test]
    fn windows_key_presses_map_to_menu_items() {
        let desks = [("1".to_string(), "decisions".to_string()), ("5".to_string(), "route".to_string())];
        let id = |vk, ctrl, shift, alt| shortcut_id(vk, ctrl, shift, alt, &desks);
        assert_eq!(id(0x30, true, false, false).as_deref(), Some("home"));
        assert_eq!(id(0x31, true, false, false).as_deref(), Some("tab:1"));
        assert_eq!(id(0x39, true, false, false).as_deref(), Some("tab:9"));
        assert_eq!(id(0x31, true, true, false).as_deref(), Some("desk:decisions"));
        assert_eq!(id(0x35, true, true, false).as_deref(), Some("desk:route"));
        // left to the page: a key with no desk, AltGr+digit (with and without Shift), no Ctrl, Ctrl+F, Ctrl+R
        assert_eq!(id(0x32, true, true, false), None);
        assert_eq!(id(0x31, true, false, true), None);
        assert_eq!(id(0x31, true, true, true), None);
        assert_eq!(id(0x31, false, false, false), None);
        assert_eq!(id(0x46, true, false, false), None);
        assert_eq!(id(0x52, true, false, false), None);
        // before the hub answered no desk is known yet
        assert_eq!(shortcut_id(0x31, true, true, false, &[]), None);
    }

    // ---- Windows: the fleet lives in WSL (#922). Pure functions, so these run on any OS.

    #[test]
    fn windows_with_no_address_goes_through_wsl() {
        assert_eq!(start_plan(true, None), Start::Wsl);
        assert_eq!(start_plan(true, Some("  ")), Start::Wsl);
        assert_eq!(start_plan(false, None), Start::Local);
        assert_eq!(start_plan(false, Some("")), Start::Local);
    }

    #[test]
    fn a_given_address_wins_on_every_os() {
        let a = "http://127.0.0.1:7399/?t=abc";
        assert_eq!(start_plan(true, Some(a)), Start::Address(a.to_string()));
        assert_eq!(start_plan(false, Some(&format!(" {} ", a))), Start::Address(a.to_string()));
    }

    #[test]
    fn windows_waits_longer_for_a_cold_distro() {
        assert_eq!(hub_wait(true).as_secs(), 60);
        assert_eq!(hub_wait(false).as_secs(), 10);
    }

    #[test]
    fn wsl_args_shape() {
        let tail = ["--exec", "bash", "-lc", "exec fleet \"$@\"", "fleet", "ui", "url", "--json"];
        assert_eq!(wsl_args(None, "ui", &["url", "--json"]), tail);
        assert_eq!(wsl_args(Some(" "), "ui", &["url", "--json"]), tail);
        let named = wsl_args(Some("Ubuntu"), "ui", &["url", "--json"]);
        assert_eq!(named[..2], ["-d", "Ubuntu"]);
        assert_eq!(named[2..], tail);
        // an argument with shell characters rides as "$@", never as shell text
        let odd = wsl_args(None, "app", &["notify", "$(touch x); `y`"]);
        assert_eq!(odd.last().unwrap(), "$(touch x); `y`");
        assert_eq!(odd[3], "exec fleet \"$@\"");
    }

    #[test]
    fn wsl_probe_asks_the_login_shell_for_fleet() {
        assert_eq!(wsl_probe_args(None), ["--exec", "bash", "-lc", "command -v fleet"]);
        assert_eq!(wsl_probe_args(Some("Ubuntu")), ["-d", "Ubuntu", "--exec", "bash", "-lc", "command -v fleet"]);
    }

    /// `wsl.exe -l -q` as Windows prints it: UTF-16LE with CRLF, sometimes a BOM; UTF-8 when WSL_UTF8=1.
    fn utf16le(s: &str, bom: bool) -> Vec<u8> {
        let mut v: Vec<u8> = if bom { vec![0xFF, 0xFE] } else { vec![] };
        for u in s.encode_utf16() {
            v.extend(u.to_le_bytes());
        }
        v
    }

    #[test]
    fn parses_wsl_list_in_utf16_and_utf8() {
        let want = vec!["Ubuntu".to_string(), "docker-desktop".to_string()];
        let text = "Ubuntu\r\ndocker-desktop\r\n\r\n";
        assert_eq!(parse_wsl_list(&utf16le(text, false)), want);
        assert_eq!(parse_wsl_list(&utf16le(text, true)), want);
        assert_eq!(parse_wsl_list(text.as_bytes()), want);
        assert_eq!(parse_wsl_list(b""), Vec::<String>::new());
        assert_eq!(parse_wsl_list(&utf16le("\r\n", false)), Vec::<String>::new());
    }

    #[test]
    fn distro_env_then_the_starters_ubuntu_then_wsl_default() {
        let l = |v: &[&str]| v.iter().map(|s| s.to_string()).collect::<Vec<_>>();
        assert_eq!(STARTER_DISTRO, "Ubuntu");
        assert_eq!(pick_distro(Some("Debian"), &l(&["Ubuntu", "Debian"])), Some("Debian".into()));
        assert_eq!(pick_distro(Some(" Debian "), &l(&[])), Some("Debian".into()));
        // WSL's default may be docker-desktop or another distro: the starter installs Ubuntu, so prefer it
        assert_eq!(pick_distro(None, &l(&["docker-desktop", "Ubuntu"])), Some("Ubuntu".into()));
        assert_eq!(pick_distro(Some(""), &l(&["docker-desktop", "ubuntu"])), Some("ubuntu".into()));
        // no Ubuntu: WSL's own default distro (no -d)
        assert_eq!(pick_distro(None, &l(&["Debian"])), None);
        assert_eq!(pick_distro(None, &l(&["Ubuntu-24.04"])), None);
    }

    #[test]
    fn wsl_state_from_the_probes() {
        let l = |v: &[&str]| v.iter().map(|s| s.to_string()).collect::<Vec<_>>();
        assert_eq!(wsl_state(None, None, false), WslState::NoLinux);
        assert_eq!(wsl_state(Some(&l(&[])), None, false), WslState::NoLinux);
        assert_eq!(wsl_state(Some(&l(&["Ubuntu"])), Some("Ubuntu"), false), WslState::NoFleet(Some("Ubuntu".into())));
        assert_eq!(wsl_state(Some(&l(&["Debian"])), None, false), WslState::NoFleet(None));
        assert_eq!(wsl_state(Some(&l(&["Ubuntu"])), Some("Ubuntu"), true), WslState::Ready);
    }

    #[test]
    fn no_fleet_says_how_to_set_up_wsl() {
        assert!(wsl_setup_text(&WslState::Ready).is_none());
        let (title, text) = wsl_setup_text(&WslState::NoLinux).unwrap();
        assert!(title.contains("WSL"), "{}", title);
        assert!(text.contains("install/windows/bootstrap.ps1"), "{}", text);
        assert!(text.contains("PowerShell"), "{}", text);
        assert!(text.contains("wsl --install -d Ubuntu"), "{}", text);
        assert!(!text.contains("python3"), "no Mac wording on Windows: {}", text);
        let (_, text) = wsl_setup_text(&WslState::NoFleet(Some("Ubuntu".into()))).unwrap();
        assert!(text.contains("Ubuntu"), "{}", text);
        assert!(text.contains("bootstrap.sh"), "{}", text);
        assert!(text.contains("FLEET_WSL_DISTRO"), "{}", text);
        let (_, text) = wsl_setup_text(&WslState::NoFleet(None)).unwrap();
        assert!(text.contains("WSL's default distribution"), "{}", text);
        for s in [WslState::NoLinux, WslState::NoFleet(None)] {
            let (t, x) = wsl_setup_text(&s).unwrap();
            assert!(!t.contains('\u{2014}') && !x.contains('\u{2014}'));
        }
    }

    #[test]
    fn hub_url_json_client_field_defaults_to_built() {
        let h: HubUrl = serde_json::from_str(r#"{"url":"http://127.0.0.1:7343/?t=a","tabs":{}}"#).unwrap();
        assert!(h.client, "an older kit without the field: assume the page is built");
        let h: HubUrl = serde_json::from_str(r#"{"url":"http://127.0.0.1:7343/?t=a","client":false}"#).unwrap();
        assert!(!h.client);
        assert!(!h.client_old, "an older kit without the field: nothing to rebuild");
        let h: HubUrl =
            serde_json::from_str(r#"{"url":"http://127.0.0.1:7343/?t=a","client":true,"clientOld":true}"#).unwrap();
        assert!(h.client && h.client_old);
    }

    #[test]
    fn a_missing_bun_says_what_to_do_and_nothing_else() {
        let err = "noise\nFAIL bun was not found. It builds the Fleet UI page. To install it, run in a terminal: X\n";
        let mac = build_error(false, "exit status: 1", err);
        assert!(mac.starts_with("bun was not found. It builds the Fleet UI page. To install it, run in a terminal:\nX\n"));
        assert!(mac.contains("Then open Fleet UI again."));
        assert!(!mac.contains("failed") && !mac.contains("FAIL") && !mac.contains("noise"), "{}", mac);
        let windows = build_error(true, "exit code: 1", err);
        assert!(windows.contains("run in Ubuntu (WSL):\nX\n") && !windows.contains("terminal"), "{}", windows);
        // the words the app looks for are the kit's own
        let kit = include_str!("../../../lib/fleet_ui.py");
        assert!(kit.contains("NO_BUN = (\"bun was not found. "));
    }

    #[test]
    fn any_other_failed_build_shows_its_last_lines() {
        let text = build_error(false, "exit status: 7", "1\n2\n3\n4\n5\n6\nFAIL fleet ui build --client: run build exited 7");
        assert!(text.starts_with("`fleet ui build --client` failed (exit status: 7); run it in a terminal"), "{}", text);
        assert!(text.ends_with("6\nFAIL fleet ui build --client: run build exited 7") && !text.contains("\n1\n"));
    }

    #[test]
    fn parses_fleet_app_output() {
        let d: Vec<Desk> = serde_json::from_str(
            r#"[{"name":"learn","title":"Learn","key":"2","pane":"fleet learn lessons","server":"ui","url":null,"alive":false}]"#,
        )
        .unwrap();
        assert_eq!((d[0].name.as_str(), d[0].key.as_str(), d[0].alive), ("learn", "2", false));
        let n: Vec<Note> = serde_json::from_str(r#"[{"id":"call:Q1","title":"DECIDE: Q1","body":"Ship?"}]"#).unwrap();
        assert_eq!(n[0].title, "DECIDE: Q1");
    }
}
