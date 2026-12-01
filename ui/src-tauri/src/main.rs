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
//   - the View menu: Cmd/Ctrl+0 opens <hub>/app/ with a fresh token, Cmd/Ctrl+1..9 forward to the web client's own
//     tab shortcuts (a native accelerator takes the keystroke before the page sees it, see tab_key_js), Cmd+R
//     reloads.
//   - the Desks menu: the legacy desk pages `fleet app urls --json` lists (Decisions, Learn, Lesson, Watch, Route) on
//     Cmd/Ctrl+Alt+<key> (Cmd+Shift+3/4/5 are the macOS screenshot keys).
// No tauri command (IPC handler): the hub page is remote and gets no IPC, and the loader page needs none.
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use serde::Deserialize;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::OnceLock;
use std::time::{Duration, Instant};
use tauri::menu::{Menu, MenuItem, PredefinedMenuItem, Submenu};
use tauri::{AppHandle, Manager, Url};
use tauri_plugin_notification::NotificationExt;

const PATH: &str = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin";
const WAIT: Duration = Duration::from_secs(10);
const STEP: Duration = Duration::from_millis(250);
const POLL: Duration = Duration::from_secs(20);

#[derive(Deserialize, Debug)]
struct HubUrl {
    url: String,
}

#[derive(Deserialize, Clone, Debug)]
struct Desk {
    name: String,
    title: String,
    url: Option<String>,
    alive: bool,
    pane: String,
    key: String,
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
    let mut child = Command::new(shell)
        .args(["-lc", "command -v fleet"])
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .ok()?;
    let started = Instant::now();
    loop {
        match child.try_wait() {
            Ok(Some(_)) => break,
            Ok(None) if started.elapsed() < LOGIN_WAIT => std::thread::sleep(Duration::from_millis(50)),
            _ => {
                let _ = child.kill();
                let _ = child.wait();
                return None;
            }
        }
    }
    let out = child.wait_with_output().ok()?;
    let line = String::from_utf8_lossy(&out.stdout).lines().last()?.trim().to_string();
    Some(PathBuf::from(line)).filter(|p| p.is_absolute())
}

/// The kit root, looked up once per run (step 3 starts a shell).
fn kit_root() -> Result<&'static Path, String> {
    static ROOT: OnceLock<Option<PathBuf>> = OnceLock::new();
    ROOT.get_or_init(|| {
        resolve_kit_root(
            std::env::var("FLEET_KIT_ROOT").ok(),
            Path::new(env!("FLEET_KIT_ROOT_BUILD")),
            &login_shell_fleet,
            home().map(|h| h.join(".config").join("fleet").join("kit-root")),
        )
    })
    .as_deref()
    .ok_or_else(|| NO_KIT.to_string())
}

fn script(name: &str) -> PathBuf {
    match kit_root() {
        Ok(root) => root.join("lib").join(name),
        Err(_) => PathBuf::from(name),
    }
}

/// `python3 lib/<name> <args>`, with a PATH a GUI app can find python3 and tmux on. FLEET_ROLE is dropped:
/// the app is the human, and the hub and every `fleet app` verb refuse any FLEET_ROLE.
fn kit_cmd(name: &str, args: &[&str]) -> Result<Command, String> {
    let root = kit_root()?;
    let path = match std::env::var("PATH") {
        Ok(p) if !p.is_empty() => format!("{}:{}", PATH, p),
        _ => PATH.to_string(),
    };
    let mut c = Command::new("python3");
    c.arg(root.join("lib").join(name)).args(args).env("PATH", path).env_remove("FLEET_ROLE");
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
        .map_err(|e| format!("can't run {}: {}", script("fleet_app.py").display(), e))?;
    if out.status.success() {
        Ok(String::from_utf8_lossy(&out.stdout).into_owned())
    } else {
        Err(format!("fleet app {} failed: {}", args.join(" "), String::from_utf8_lossy(&out.stderr).trim()))
    }
}

/// The hub URL (with ?t=TOKEN) when the hub answers, else None.
fn hub_url() -> Option<String> {
    let out = fleet_ui(&["url", "--json"]).ok()?.stdin(Stdio::null()).stderr(Stdio::null()).output().ok()?;
    if !out.status.success() {
        return None;
    }
    let parsed: HubUrl = serde_json::from_slice(&out.stdout).ok()?;
    Some(parsed.url)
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
fn find_or_start() -> Result<String, String> {
    if let Some(u) = hub_url() {
        return Ok(u);
    }
    let mut child = fleet_ui(&["serve"])?
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|e| format!("can't run python3 {} serve: {}", script("fleet_ui.py").display(), e))?;
    let started = Instant::now();
    while started.elapsed() < WAIT {
        if let Ok(Some(status)) = child.try_wait() {
            return Err(format!("`fleet ui serve` exited early ({}); run it in a terminal to see why", status));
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
    Err(format!(
        "no answer from the hub after {} s (python3 {} serve)",
        WAIT.as_secs(),
        script("fleet_ui.py").display()
    ))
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

/// Point the window at <hub>/app/, read fresh each time (a restarted hub has a new token). Off the main thread:
/// starting the hub can take seconds.
fn open_hub(app: AppHandle) {
    std::thread::spawn(move || {
        if let Err(e) = kit_root() {
            eprintln!("fleet ui: {}", e);
            let text = format!("{} (or write the kit path into ~/.config/fleet/kit-root)", NO_KIT);
            show_error(&app, "Can't find the fleet kit.", &text);
            return;
        }
        let res = find_or_start().and_then(|hub| app_url(&hub)).and_then(|url| navigate(&app, url));
        if let Err(e) = res {
            eprintln!("fleet ui: {}", e);
            show_error(&app, "The fleet hub did not answer.", &e);
        }
    });
}

fn desk_list(start: bool) -> Result<Vec<Desk>, String> {
    let raw = fleet_app(&[if start { "serve" } else { "urls" }, "--json"])?;
    serde_json::from_str(&raw).map_err(|e| format!("bad fleet app output: {}", e))
}

/// Point the window at one legacy desk page (`fleet app serve --json` starts the hub when it is down).
fn open_desk(app: AppHandle, name: String) {
    std::thread::spawn(move || {
        let res = desk_list(true).and_then(|list| {
            let d = list.into_iter().find(|d| d.name == name).ok_or(format!("no desk {}", name))?;
            match (d.alive, d.url) {
                (true, Some(u)) => navigate(&app, Url::parse(&u).map_err(|e| e.to_string())?),
                _ => Err(format!("{} is not running; in the pane: {}", d.title, d.pane)),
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
    for d in desk_list(false).unwrap_or_default() {
        let accel = format!("CmdOrCtrl+Alt+{}", d.key);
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

fn main() {
    tauri::Builder::default()
        .plugin(tauri_plugin_notification::init())
        .setup(|app| {
            let h = app.handle().clone();
            app.set_menu(menu(&h)?)?;
            app.on_menu_event(|app, ev| on_menu(app, ev.id().as_ref()));
            open_hub(h.clone());
            notify_loop(h);
            Ok(())
        })
        .run(tauri::generate_context!())
        .expect("error while running Fleet UI");
}

#[cfg(test)]
mod tests {
    use super::{app_url, resolve_kit_root, tab_key_js, Desk, Note, NO_KIT};
    use std::cell::Cell;
    use std::path::{Path, PathBuf};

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
