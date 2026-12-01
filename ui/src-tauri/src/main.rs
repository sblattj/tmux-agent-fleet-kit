// Fleet UI: a thin window on the fleet hub's web client (<hub>/app/).
//
// The app bundles no client code. It asks `lib/fleet_ui.py url --json` where the hub is, starts
// `lib/fleet_ui.py serve` when the hub is not answering, waits up to 10 s for it, then points its one window at
// <origin>/app/?t=<token>. The bundled page (loader/index.html) only says "Starting the fleet hub..." until then,
// and shows the error when the hub never answers. The window navigates to the hub instead of loading the client
// from tauri:// because the hub refuses cross-origin POSTs (see docs/ui/fleet-ui-spec.md).
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use serde::Deserialize;
use std::path::PathBuf;
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};
use tauri::{AppHandle, Manager, Url};

const PATH: &str = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin";
const WAIT: Duration = Duration::from_secs(10);
const STEP: Duration = Duration::from_millis(250);

#[derive(Deserialize, Debug)]
struct HubUrl {
    url: String,
}

fn kit_root() -> PathBuf {
    std::env::var("FLEET_KIT_ROOT")
        .map(PathBuf::from)
        .unwrap_or_else(|_| PathBuf::from(env!("FLEET_KIT_ROOT_BUILD")))
}

fn script() -> PathBuf {
    kit_root().join("lib").join("fleet_ui.py")
}

/// `python3 lib/fleet_ui.py <args>`, with a PATH a GUI app can find python3 and tmux on. FLEET_ROLE is dropped:
/// the app is the human, and the hub refuses any FLEET_ROLE.
fn hub_cmd(args: &[&str]) -> Command {
    let path = match std::env::var("PATH") {
        Ok(p) if !p.is_empty() => format!("{}:{}", PATH, p),
        _ => PATH.to_string(),
    };
    let mut c = Command::new("python3");
    c.arg(script()).args(args).env("PATH", path).env_remove("FLEET_ROLE");
    c
}

/// The hub URL (with ?t=TOKEN) when the hub answers, else None.
fn hub_url() -> Option<String> {
    let out = hub_cmd(&["url", "--json"]).stdin(Stdio::null()).stderr(Stdio::null()).output().ok()?;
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
    let mut child = hub_cmd(&["serve"])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|e| format!("can't run python3 {} serve: {}", script().display(), e))?;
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
        script().display()
    ))
}

fn show_error(app: &AppHandle, text: &str) {
    if let Some(w) = app.get_webview_window("main") {
        let arg = serde_json::to_string(text).unwrap_or_else(|_| "\"error\"".into());
        let _ = w.eval(&format!("window.fleetUiError && window.fleetUiError({})", arg));
    }
}

fn open_hub(app: AppHandle) {
    std::thread::spawn(move || {
        let res = find_or_start().and_then(|hub| app_url(&hub));
        match res {
            Ok(url) => match app.get_webview_window("main") {
                Some(w) => {
                    if let Err(e) = w.navigate(url) {
                        show_error(&app, &e.to_string());
                    }
                }
                None => eprintln!("fleet ui: no main window"),
            },
            Err(e) => {
                eprintln!("fleet ui: {}", e);
                show_error(&app, &e);
            }
        }
    });
}

fn main() {
    tauri::Builder::default()
        .setup(|app| {
            open_hub(app.handle().clone());
            Ok(())
        })
        .run(tauri::generate_context!())
        .expect("error while running Fleet UI");
}

#[cfg(test)]
mod tests {
    use super::app_url;

    #[test]
    fn app_url_keeps_origin_and_token() {
        let u = app_url("http://127.0.0.1:7343/?t=abc123").unwrap();
        assert_eq!(u.as_str(), "http://127.0.0.1:7343/app/?t=abc123");
    }

    #[test]
    fn app_url_needs_a_token() {
        assert!(app_url("http://127.0.0.1:7343/").is_err());
    }
}
