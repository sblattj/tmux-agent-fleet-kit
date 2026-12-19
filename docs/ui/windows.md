# Fleet UI on Windows (the fleet in WSL)

**Status: unproven.** The app side ran in a Windows 11 Arm VM against a fleet in WSL 1. WSL 2 does not start in a
Windows VM on a Mac, so no fleet has run in WSL 2 yet, and nothing has run on an Intel or AMD PC. Windows is not a
supported platform until the [real PC check](#real-pc-check) below passes on a Windows 11 PC with WSL 2 (#922).

## How it works

The fleet runs in Linux. On Windows the app runs no Python of its own: every kit command goes through WSL,

```text
wsl.exe [-d DISTRO] --exec bash -lc 'exec fleet "$@"' fleet <ui|app> <verb> ...
```

a login shell, so `fleet` comes from `~/.local/bin` on the login PATH (`bootstrap.sh` puts it in `~/.profile`).
The arguments ride as `"$@"`, never as shell text.

| Step | What the app does |
|---|---|
| Distro | `FLEET_WSL_DISTRO` (a Windows user environment variable), else `Ubuntu` when `wsl.exe -l -q` lists it (what `install/windows/bootstrap.ps1` installs), else WSL's default distribution |
| Probe | Once per open: `wsl.exe -l -q` (20 s bound), then `command -v fleet` in that distro's login shell (60 s bound, a cold WSL 2 distro boots first) |
| No Linux | `wsl.exe` fails or lists no distro: the window says to run the PowerShell starter (`irm .../install/windows/bootstrap.ps1 \| iex`), or `wsl --install -d Ubuntu` and `bootstrap.sh` by hand. No 60 s wait |
| No kit | The distro answers but has no `fleet`: the window names the distro, the starter and the `bootstrap.sh` line, and `FLEET_WSL_DISTRO` |
| Hub | `fleet ui url --json`; when the hub is not answering, `fleet ui serve` through `wsl.exe`, up to 60 s (10 s on macOS and Linux) |
| Page | When `fleet ui url --json` says `"client": false`, the app runs `fleet ui build --client` once (bun install + vite build, no Tauri build in Linux), then opens the hub. `bootstrap.sh` runs the same build on Linux |
| Menus | The Desks menu and the 20 s notify poll start only after the hub answers, so a missing or cold WSL never holds up the window |
| Shortcuts | Ctrl+0, Ctrl+1..9 and Ctrl+Shift+<desk key>. While the page has focus WebView2 gets the keys and the menu never sees them, so the app asks WebView2 for them (`AcceleratorKeyPressed`, #983). Ctrl+Alt is not used: it is AltGr. Built and type-checked for Windows, not yet pressed on a real one |
| Closing | The app never kills the `wsl.exe` child that started the hub, so the hub stays up after the window closes (seen on WSL 1) |

The hub listens on 127.0.0.1 inside Linux. WSL 2 forwards a Linux localhost port to Windows' localhost by default
(NAT mode), and the starter sets `networkingMode=mirrored`, where both sides share it.

`FLEET_UI_HUB_URL` (any OS): a hub URL with its `?t=` token, for example the far end of an ssh tunnel to a fleet on
another machine (`fleet ui url` there prints it). The app opens it as given and starts no hub; the Desks menu and
notifications still come from the local kit (in WSL on Windows), so with no kit there they stay empty.

## Claude's first-run screens

A desk's first start in a new Linux user stops on Claude Code's first-run screens. What the kit does about each:

| Screen | Kit |
|---|---|
| Theme picker, then the security note | Claude's onboarding, shown before and at the first sign-in. The kit treats the theme picker as a sign-in screen (types nothing into it, hands it to AUTH). Run `claude` once inside Ubuntu and sign in before `fleet desks up` |
| Folder trust | Pre-accepted for each lane's directory (`fleet launch`, #326; `install/claude.sh --trust DIR`) |
| Bypass Permissions accept | Named, never answered: `fleet launch` reports the pane waiting on it. Accept it once in the pane (`fleet attach`) |
| Plugin install dialogs | Turned off by `install/claude.sh` (#69) |

## Real PC check

Run on a Windows 11 PC (build 22621 or newer) with WSL 2, once on x64, and on Arm if one is at hand. Each line is
pass or fail, with a screenshot or the command output. Windows stays unproven until every line in part A passes.

Before it: this branch, the Ubuntu bootstrap (#916) and the Windows starter (#917) are on `main` and in a kit release
(the starter and `bootstrap.sh` install the newest release tag), and the app is a `ui-release` build of that `main`
(a `workflow_dispatch` run keeps its artifacts for 7 days).

### A. Must pass

1. In a normal PowerShell, `irm https://raw.githubusercontent.com/sblattj/tmux-agent-fleet-kit/main/install/windows/bootstrap.ps1 | iex`
   finishes with "done", across the restart it asks for. `wsl -l -v` shows `Ubuntu` at VERSION 2.
2. In Ubuntu, from PowerShell: `wsl -d Ubuntu --exec bash -lc 'command -v fleet bun node uv; node --version'` prints
   four paths and node 22 or newer. `wsl -d Ubuntu --exec bash -lc 'ls "$(dirname "$(readlink -f "$(command -v fleet)")")/../ui/dist/index.html"'`
   shows the built page.
3. Install the app from the CI artifact (`fleet-ui-<version>-windows-x64-setup.exe`). SmartScreen warns once (More
   info, Run anyway). Open Fleet UI with no `FLEET_UI_HUB_URL` set: within 60 s of a cold start (`wsl --shutdown`
   first) the hub page opens with its tabs.
4. Close the app (Alt+F4). After 2 minutes and after 10 minutes, `wsl -d Ubuntu --exec bash -lc 'fleet ui url'`
   still answers. Reopen the app: it opens the same hub without starting a second one. (WSL 2 may stop an idle
   distro; if the hub is gone, note how long it lasted.)
5. Before step 1 on a PC with no WSL (or after `wsl --unregister Ubuntu` on a spare PC): open the app. Within a few
   seconds it says "Set up WSL to run the fleet." with the PowerShell line, and does not wait 60 s.
6. With Ubuntu set up but the kit absent (a second distro: `wsl --install -d Debian`, `FLEET_WSL_DISTRO=Debian` in
   the Windows user environment, then reopen the app): it says "The fleet kit is not set up in WSL." and names
   Debian. Remove the variable afterwards.
7. Delete the page (`rm -r ~/.local/share/tmux-agent-fleet-kit/ui/dist`, the starter's kit clone), stop the hub, open the app: it
   shows "Building the fleet page..." and then the hub page, never "client is not built".
8. Run `claude` once in Ubuntu and sign in, then `fleet desks up` in Ubuntu. The app's lane tabs show the desks
   live; typing into the ROUTE desk from the app reaches its pane.
9. On the hub, `netstat -ano | findstr 7343` in PowerShell shows it on 127.0.0.1 (or ::1) only, never 0.0.0.0, and
   `curl http://127.0.0.1:7343/api/v1/health` without the token gets 403.

### B. Worth recording

10. Mirrored mode on and off (`networkingMode` in `%USERPROFILE%\.wslconfig`, then `wsl --shutdown`): the app finds
    the hub both ways.
11. The chat box and a call card: launch one worker lane with a goal, open a DECIDE call; answer it from the app.
12. The Desks menu lists the desks once the hub is up; a 1.0 fleet has Decisions and Route only.
    Click into the page first, then press Ctrl+Shift+1 (Decisions: the CMD tab), Ctrl+Shift+5 (Route), Ctrl+0 (back to the app
    page) and Ctrl+2 (the second tab): each does what clicking the menu item does, once per press. Repeat with a
    lane's Terminal view focused. On a German or French layout AltGr+2 and AltGr+3 still type their character.
13. A notification for a new call shows as a Windows toast.
14. cdp-toolkit in Ubuntu reaches the Windows browser the starter set up (`curl -fsS 127.0.0.1:9222/json/version`
    in Ubuntu).
15. Cold-start timing: seconds from opening the app to the hub page after `wsl --shutdown`.
