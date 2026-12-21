# Fleet UI on Windows (the fleet in WSL)

**Status: unproven.** The app side ran in a Windows 11 Arm VM against a fleet in WSL 1. WSL 2 does not start in a
Windows VM on a Mac, so no fleet has run in WSL 2 yet, and nothing has run on an Intel or AMD PC. Windows is not a
supported platform until the [real PC check](#real-pc-check) below passes on a Windows 11 PC with WSL 2 (#922).

## Set up a PC with one line

Open PowerShell from the Start menu (a normal window, not "as administrator"), paste this and press Enter:

```powershell
irm https://sblattj.github.io/win | iex
```

That address holds a few lines of PowerShell that download `install/windows/bootstrap.ps1` from this repo's `main` and
run it, so it is always the current one. If it does not answer, the long form does the same:

```powershell
irm https://raw.githubusercontent.com/sblattj/tmux-agent-fleet-kit/main/install/windows/bootstrap.ps1 | iex
```

Keep the `https://`. Without it Windows PowerShell asks over plain http first, where someone on the same network could
answer with a script of their own.

With options: `& ([scriptblock]::Create((irm https://sblattj.github.io/win))) -DryRun`.

What the person sees:

1. A few sentences saying what will happen. The setup asks no questions.
2. Two Windows permission prompts, one to install WSL and one to install Git: choose Yes both times. A PC that already
   has one of them shows no prompt for it. The `-Wsl1` option can ask once more, to turn WSL 1 on.
3. Perhaps a request to restart Windows. After signing in again the setup opens and carries on by itself. If it has
   not opened after a minute, paste the same line again: it picks up where it stopped.
4. Ten numbered steps, then a list of checks, each `PASS`, `FAIL` or `SKIP`. A skipped check says why and is not a
   pass. Fleet UI and the browser may open and close by themselves; the setup then minimizes what it opened.
5. `done`, and one step left for the person: open Ubuntu and type `fleet start`. The first time it opens Claude for
   them to sign in and to accept Bypass Permissions mode (see [Claude's first-run screens](#claudes-first-run-screens)),
   then it starts the desks. Later, the same command just starts the desks. After a restart of Windows they come back
   by themselves (see [Start at sign-in](#start-at-sign-in)).

If PowerShell only says "Unable to connect to the remote server", the PC is offline and nothing has started: connect,
then paste the line again. If anything stops it, paste the same line again: what is already done is kept. Nothing running is stopped on a rerun,
except that a changed `.wslconfig` restarts WSL once.

**The app.** The setup takes the newest `ui-v*` release that has a Windows installer (0.2.0 or newer), over GitHub's
public API with no sign-in, checks the download against the release's `SHA256SUMS`, and installs it quietly for this
Windows user. The same or a newer installed app is kept. With no such release it says so and carries on.

**The choices it makes** (each has an option, or `-Ask` to be asked): Ubuntu; a Linux user named after the Windows
user, with no password (set one with `wsl -d Ubuntu -u root -- passwd NAME`); Edge, else the first Chromium browser
it finds. `-NoApp`, `-NoClaude`, `-NoBrowser` and `-NoKit` leave parts out, and `-DryRun` changes nothing. All
options are at the top of `install/windows/bootstrap.ps1`.

**Ubuntu's usage reports stay off.** A new Ubuntu asks on its first open whether to send usage reports to Canonical,
with yes filled in, and would take `fleet start` as the answer. The setup answers no for its own `wsl_setup` reports
(Ubuntu then sends Canonical only a note that says "opted out") and says so. An answer the person gave before is kept.
To share them: `ubuntu-insights consent wsl_setup -s=true` in Ubuntu.

**The report.** `fleet-setup-report.txt` on the Desktop, replaced by each run and written after a failure too:
versions, the steps, the checks and any error text. User names, the PC's name, home folders, email and network
addresses and tokens are taken out. Nothing is uploaded; the person sends the file to whoever is helping. A stop for
a restart writes a short one that says Windows must be restarted, with no checks yet; the finished run replaces it. A
dry run and a wrong option write none.

| Check in the report | [Real PC check](#real-pc-check) line |
|---|---|
| Ubuntu runs on WSL 2 | 1 |
| The fleet and its tools are in Ubuntu; The fleet page is built | 2 |
| Fleet UI is installed; Fleet UI opens the fleet (with the seconds it took; from a cold start when the run installed Ubuntu) | 3, 16 |
| The fleet stays up after Fleet UI closes (2 minutes); Fleet UI comes back to the same fleet | 4, without its 10 minutes |
| Only this PC can reach the fleet; The fleet refuses a visitor without its key | 9 |
| Ubuntu reaches the browser | 15 |

Lines 5 to 8 and 10 to 14 need a person: they take something away from the PC, change its network mode, or need
Claude signed in. "Fleet UI opens the fleet" means its window opened and the hub answered; what the window shows
still needs a look.

## Start at sign-in

Once the kit is in Ubuntu, the setup registers one task in Windows' Task Scheduler, `FleetStartAtSignIn-<Windows user>`
(#1028). When that person signs in, it runs `fleet start --at-sign-in` in Ubuntu. That brings back the desks that
should run, each on its own session, the schedule and the relay agent.

- A desk you stopped (`fleet stop`) or switched off (`fleet desks off`), a relay you stopped (`fleet relay stop`) and a
  schedule you stopped (`fleet schedule stop`) stay stopped. Worker lanes are not reopened: `fleet restore` does that.
- Nothing starts on a fleet that never ran, and no desk starts while Claude is signed out or Bypass Permissions mode is
  not accepted. Type `fleet start` for those.
- It starts at sign-in, not when the PC turns on: a PC that waits at the sign-in screen runs no fleet.
- It runs as you, without admin rights and with no window of its own. It stays in the background while a lane, a desk
  or the relay agent runs, because WSL 2 can shut Linux down once nothing started from Windows is left in it.
- Its log, in Ubuntu: `~/.local/state/fleet/log/start-at-sign-in.log`.

To turn it off, in PowerShell: `schtasks /Delete /TN "FleetStartAtSignIn-$env:USERNAME" /F`, or disable the task in
Task Scheduler. A later run of the setup leaves it off; run the setup with `-StartAtSignIn` to have it back. If Windows
refuses the task, the setup says so and carries on. A PC set up before this existed gets it the next time the setup
line is pasted.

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
| Page | When `fleet ui url --json` says `"client": false`, the app runs `fleet ui build --client` once (the ready page of this kit version, else bun install + vite build; no Tauri build in Linux), then opens the hub. `"clientOld": true` (a page from an older kit) runs the same build, and the old page opens if it fails. `bootstrap.sh` runs the same build on Linux |
| Menus | The Desks menu and the 20 s notify poll start only after the hub answers, so a missing or cold WSL never holds up the window |
| Shortcuts | Ctrl+0, Ctrl+1..9 and Ctrl+Shift+<desk key>. While the page has focus WebView2 gets the keys and the menu never sees them, so the app asks WebView2 for them (`AcceleratorKeyPressed`, #983). Ctrl+Alt is not used: it is AltGr. Built and type-checked for Windows, not yet pressed on a real one |
| Opening it again | One copy runs at a time (#1013, from app 0.3.1): opening Fleet UI again brings the running window back from minimized. If it shows an error, or its hub is gone, it opens the hub again. After a change to `FLEET_WSL_DISTRO`, close the app first: the running copy does not see it |
| Closing | The app never kills the `wsl.exe` child that started the hub, so the hub stays up after the window closes (seen on WSL 1) |

The hub listens on 127.0.0.1 inside Linux. WSL 2 forwards a Linux localhost port to Windows' localhost by default
(NAT mode), and the starter sets `networkingMode=mirrored`, where both sides share it.

`FLEET_UI_HUB_URL` (any OS): a hub URL with its `?t=` token, for example the far end of an ssh tunnel to a fleet on
another machine (`fleet ui url` there prints it). The app opens it as given and starts no hub; the Desks menu and
notifications still come from the local kit (in WSL on Windows), so with no kit there they stay empty. Such a copy
runs beside the app, and each start opens one more: the one-copy rule leaves it out.

## Claude's first-run screens

A desk's first start in a new Linux user stops on Claude Code's first-run screens. What the kit does about each:

| Screen | Kit |
|---|---|
| Theme picker, then the security note | Claude's onboarding, shown before and at the first sign-in. The kit treats the theme picker as a sign-in screen (types nothing into it, hands it to AUTH). `fleet start` opens Claude for it before any desk starts |
| Folder trust | `fleet start` runs the desks in `~/fleet`, a folder the kit makes and marks as trusted (`install/claude.sh --trust`). Any other folder is the person's to accept: `fleet launch` stops and prints the command. In the home folder Claude keeps a yes for that session only, so desks started there stop at this screen every time |
| Bypass Permissions accept | Never answered by the kit. `fleet start` says what it means and which keys to press (the default is "No, exit": Down arrow, then Enter), opens Claude once, and starts no desk until Claude has recorded the yes. With `fleet desks up` alone, the launch fails and names the pane |
| Plugin install dialogs | Turned off by `install/claude.sh` (#69) |

## Real PC check

Run on a Windows 11 PC (build 22621 or newer) with WSL 2, once on x64, and on Arm if one is at hand. Each line is
pass or fail, with a screenshot or the command output. Windows stays unproven until every line in part A passes.

Before it: this branch, the Ubuntu bootstrap (#916) and the Windows starter (#917) are on `main` and in a kit release
(the starter and `bootstrap.sh` install the newest release tag), and the app is a `ui-release` build of that `main`
(a `workflow_dispatch` run keeps its artifacts for 7 days).

### A. Must pass

1. In a normal PowerShell, `irm https://sblattj.github.io/win | iex`
   finishes with "done", across the restart it asks for. `wsl -l -v` shows `Ubuntu` at VERSION 2.
2. In Ubuntu, from PowerShell: `wsl -d Ubuntu --exec bash -lc 'command -v fleet bun node uv; node --version'` prints
   four paths and node 22 or newer. `wsl -d Ubuntu --exec bash -lc 'ls $(dirname $(readlink -f $(command -v fleet)))/../ui/dist/index.html'`
   shows the built page.
3. The app is installed (the starter does it; by hand, run `fleet-ui-<version>-windows-x64-setup.exe` from the
   release or the CI artifact, where SmartScreen warns once: More info, Run anyway). Open Fleet UI with no `FLEET_UI_HUB_URL` set: within 60 s of a cold start (`wsl --shutdown`
   first) the hub page opens with its tabs.
4. Close the app (Alt+F4). After 2 minutes and after 10 minutes, `wsl -d Ubuntu --exec bash -lc 'fleet ui url'`
   still answers. Reopen the app: it opens the same hub without starting a second one. (WSL 2 may stop an idle
   distro; if the hub is gone, note how long it lasted.)
5. Before step 1 on a PC with no WSL (or after `wsl --unregister Ubuntu` on a spare PC): open the app. Within a few
   seconds it says "Set up WSL to run the fleet." with the PowerShell line, and does not wait 60 s.
6. With Ubuntu set up but the kit absent (a second distro: `wsl --install -d Debian`, `FLEET_WSL_DISTRO=Debian` in
   the Windows user environment, then close and reopen the app): it says "The fleet kit is not set up in WSL." and names
   Debian. Remove the variable afterwards.
7. Delete the page (`rm -r ~/.local/share/tmux-agent-fleet-kit/ui/dist`, the starter's kit clone), stop the hub, open the app: it
   shows "Building the fleet page..." and then the hub page, never "client is not built".
8. In Ubuntu run `fleet start`, sign in and accept as it says. No desk stops at a Claude screen. In a new PowerShell
   `claude --version` answers too. The app's lane tabs show the desks
   live; typing into the ROUTE desk from the app reaches its pane.
9. On the hub, `netstat -ano | findstr 7343` in PowerShell shows it on 127.0.0.1 (or ::1) only, never 0.0.0.0, and
   `curl http://127.0.0.1:7343/api/v1/health` without the token gets 403.

10. After step 8, restart Windows and sign in. No window opens and nothing takes the focus. Within two minutes
    `wsl -d Ubuntu --exec bash -lc 'fleet ls'` shows the desks live, and they still are after 15 minutes with no
    Ubuntu window and no app open. The setup asked for no admin rights to register it.

### B. Worth recording

11. Mirrored mode on and off (`networkingMode` in `%USERPROFILE%\.wslconfig`, then `wsl --shutdown`): the app finds
    the hub both ways.
12. The chat box and a call card: launch one worker lane with a goal, open a DECIDE call; answer it from the app.
13. The Desks menu lists the desks once the hub is up; a 1.0 fleet has Decisions and Route only.
    Click into the page first, then press Ctrl+Shift+1 (Decisions: the main screen), Ctrl+Shift+5 (Route), Ctrl+0 (back to the app
    page) and Ctrl+2 (the second tab): each does what clicking the menu item does, once per press. Repeat with a
    lane's Terminal view focused. Then open the Desks menu with the mouse, press Esc twice and try the keys again: after
    one Esc Windows is still in menu mode and the keys do nothing. On a German or French layout AltGr+2 and AltGr+3 still type their character.
14. A notification for a new call shows as a Windows toast.
15. cdp-toolkit in Ubuntu reaches the Windows browser the starter set up (`curl -fsS 127.0.0.1:9222/json/version`
    in Ubuntu).
16. Cold-start timing: seconds from opening the app to the hub page after `wsl --shutdown`.
