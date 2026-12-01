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
use std::path::PathBuf;
use std::process::{Command, Stdio};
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

fn kit_root() -> PathBuf {
    std::env::var("FLEET_KIT_ROOT")
        .map(PathBuf::from)
        .unwrap_or_else(|_| PathBuf::from(env!("FLEET_KIT_ROOT_BUILD")))
}

fn script(name: &str) -> PathBuf {
    kit_root().join("lib").join(name)
}

/// `python3 lib/<name> <args>`, with a PATH a GUI app can find python3 and tmux on. FLEET_ROLE is dropped:
/// the app is the human, and the hub and every `fleet app` verb refuse any FLEET_ROLE.
fn kit_cmd(name: &str, args: &[&str]) -> Command {
    let path = match std::env::var("PATH") {
        Ok(p) if !p.is_empty() => format!("{}:{}", PATH, p),
        _ => PATH.to_string(),
    };
    let mut c = Command::new("python3");
    c.arg(script(name)).args(args).env("PATH", path).env_remove("FLEET_ROLE");
    c
}

/// One `fleet ui` verb (lib/fleet_ui.py): `url` or `serve`.
fn fleet_ui(args: &[&str]) -> Command {
    kit_cmd("fleet_ui.py", args)
}

/// One `fleet app` verb (lib/fleet_app.py) and its stdout.
fn fleet_app(args: &[&str]) -> Result<String, String> {
    let out = kit_cmd("fleet_app.py", args)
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
    let out = fleet_ui(&["url", "--json"]).stdin(Stdio::null()).stderr(Stdio::null()).output().ok()?;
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
    let mut child = fleet_ui(&["serve"])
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

fn show_error(app: &AppHandle, text: &str) {
    if let Some(w) = app.get_webview_window("main") {
        let arg = serde_json::to_string(text).unwrap_or_else(|_| "\"error\"".into());
        let _ = w.eval(&format!("window.fleetUiError && window.fleetUiError({})", arg));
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
        let res = find_or_start().and_then(|hub| app_url(&hub)).and_then(|url| navigate(&app, url));
        if let Err(e) = res {
            eprintln!("fleet ui: {}", e);
            show_error(&app, &e);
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
    use super::{app_url, tab_key_js, Desk, Note};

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
