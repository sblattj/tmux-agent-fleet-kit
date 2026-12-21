<#
bootstrap.ps1: set up tmux-agent-fleet-kit on a Windows PC with one pasted line (see docs/ui/windows.md).
The fleet itself runs in Linux under WSL; this script gets Windows ready for it, runs the kit's own bootstrap.sh
inside WSL, installs the Fleet UI app, checks the result and leaves one report file on the Desktop.

  irm https://raw.githubusercontent.com/sblattj/tmux-agent-fleet-kit/main/install/windows/bootstrap.ps1 | iex

Paste that into a normal (not admin) PowerShell window. It asks nothing. Windows asks for permission twice, once for
WSL and once for Git, each only when it has to be installed, and may need one restart; the script then carries on by
itself. Paste the same line again at any time: every step checks first and skips what is already done. With options:

  & ([scriptblock]::Create((irm https://raw.githubusercontent.com/sblattj/tmux-agent-fleet-kit/main/install/windows/bootstrap.ps1))) -DryRun
  powershell -ExecutionPolicy Bypass -File bootstrap.ps1 [-DryRun] [options]

Steps:
  1. windows   Windows build and CPU; WSL 2 needs build 19041 or newer, the shared localhost needs 22621 (Windows 11)
  2. wsl       WSL is installed (wsl --install --no-distribution, elevated). When Windows needs a restart the script
               registers itself to run again at the next sign-in (HKCU RunOnce), asks you to restart, and stops
  3. distro    the Linux distribution (-Distro, default Ubuntu) is installed, and has a Linux user of your own as its
               default user, named after your Windows user. It gets no password: `wsl -u root` is the way to act as
               root, and `wsl -u root -- passwd NAME` sets one later
  4. network   WSL 2: networkingMode=mirrored in %USERPROFILE%\.wslconfig, so Linux reaches the Windows browser on
               127.0.0.1. WSL 1 shares localhost already. An existing other networkingMode is kept, with a warning
  5. browser   the Chromium browser the fleet drives (Edge, else the first one found; -Browser
               edge|chrome|brave|vivaldi): a launcher that starts it with its debug port on 127.0.0.1 (-Port, default
               9222), plus a Start menu shortcut
  6. cdp env   CDP_PORT and CDP_BROWSER_APP in Linux (~/.bashrc, and ~/.zshenv when the login shell is zsh):
               the port and the browser picked here. How Linux reaches the Windows browser is cdp-toolkit's job
  7. kit       as root in Linux: install/linux-root.sh (the apt packages); then as your Linux user: bootstrap.sh
               (curl ... | bash -s -- --no-desks --yes <-BootstrapArgs>), both from the kit's newest release tag. Then
               one scheduled task for your Windows user, FleetStartAtSignIn-<user>: at sign-in, without a window, it
               runs `fleet start --at-sign-in` in Linux, so the desks and the relay come back after a restart. Remove
               it with: schtasks /Delete /TN FleetStartAtSignIn-<user> /F   A later run leaves it removed
  8. claude    Claude Code for PowerShell (Anthropic's install.ps1), and Git for Windows (winget) when git is missing
  9. app       the Fleet UI app: the newest ui-v* GitHub release with a Windows installer, no sign-in, checked against
               the release's SHA256SUMS, installed quietly for this Windows user. None published: says so, carries on
 10. checks    WSL 2, the tools, the page, the app and the hub (opened, closed and opened again), who can reach the
               hub, the browser from Linux. Each is PASS, FAIL or SKIP; a skipped check is never counted as passed

The report: fleet-setup-report.txt on the Desktop, replaced by each run, also after a failure. It holds versions, the
steps, the checks and any error text, with user names, the PC's name, home folders, addresses and tokens taken out.
Nothing is uploaded.

Options:
  -DryRun          print every step, change nothing (only read-only checks run; bootstrap.sh runs with --dry-run)
  -Ask             ask: the Linux user name and password, the browser, and bootstrap.sh's own questions
  -Yes             never ask (the default now; kept for older command lines)
  -Distro NAME     the WSL distribution (default Ubuntu)
  -LinuxUser NAME  your Linux user name (default: made from your Windows user name)
  -Browser NAME    edge, chrome, brave or vivaldi (default: edge, else the first one installed)
  -Port N          the browser debug port (default 9222)
  -Wsl1            use WSL 1 (for a PC or VM where WSL 2 cannot start)
  -NoBrowser       skip steps 5 and 6 and the browser check
  -NoClaude        skip step 8
  -NoKit           skip step 7 and the checks of the fleet
  -NoApp           skip step 9 and the checks of the app
  -StartAtSignIn   put the start at sign-in back after you removed or disabled it
  -BootstrapArgs   arguments handed to bootstrap.sh, e.g. -BootstrapArgs '--human','Sam','--github-user','sam'
                   (a list: from cmd.exe use powershell -Command "& .\bootstrap.ps1 -BootstrapArgs '--human','Sam'";
                   powershell -File would hand the list over as one string)
Exit: 0 done, 1 a step or a check failed, 2 bad usage, 3 restart Windows (the script runs again after you sign in).
#>
[CmdletBinding()]
param(
  [switch]$DryRun,
  [switch]$Ask,
  [switch]$Yes,
  [string]$Distro = 'Ubuntu',
  [string]$LinuxUser = '',
  [string]$Browser = '',
  [int]$Port = 9222,
  [switch]$Wsl1,
  [switch]$NoBrowser,
  [switch]$NoClaude,
  [switch]$NoKit,
  [switch]$NoApp,
  [switch]$StartAtSignIn,
  [string[]]$BootstrapArgs = @()
)

# Test seams (the kit's tests run this under pwsh on Linux with a fake wsl). Unset on a real PC.
#   FLEET_WIN_WSL           the wsl command (default wsl.exe)
#   FLEET_WIN_BUILD         the Windows build number
#   FLEET_WIN_ELEVATE       a command run as `<cmd> <exe> <args...>` instead of the Windows admin prompt
#   FLEET_WIN_RUNONCE       a file the resume command is written to instead of HKCU RunOnce
#   FLEET_WIN_RUNONCE_WAIT  seconds the resume command must stay registered before it counts (5)
#   FLEET_WIN_SCHTASKS      instead of schtasks.exe; FLEET_WIN_SID the Windows user's id
#   FLEET_WIN_USERPATH      a file holding the user's PATH instead of HKCU\Environment
#   FLEET_WIN_RESTART_PENDING a file whose presence means "Windows has a restart pending" instead of the CBS key
#   FLEET_WIN_HOME          instead of %USERPROFILE%; FLEET_WIN_LOCALAPPDATA instead of %LOCALAPPDATA%
#   FLEET_WIN_BROWSER_ROOTS ';'-separated dirs searched for browsers instead of Program Files and %LOCALAPPDATA%
#   FLEET_WIN_START         a command run as `<cmd> <launcher>` instead of starting the browser
#   FLEET_WIN_CLAUDE_INSTALL a command run instead of Anthropic's install.ps1; FLEET_WIN_WINGET instead of winget
#   FLEET_WIN_CLAUDE_CMD, FLEET_WIN_GIT_CMD the command names probed (default claude, git)
#   FLEET_WIN_STARTER_URL   where the resume copy is downloaded from when the script was piped in
#   FLEET_WIN_DESKTOP       the folder the report goes to instead of the Desktop
#   FLEET_WIN_APP_API       the repo's GitHub API base; FLEET_WIN_APP_MIN the oldest app version accepted
#   FLEET_WIN_APP_SETUP     a command run as `<cmd> <setup.exe> /S` instead of the installer itself
#   FLEET_WIN_APP_VERSION   a file holding the installed app's version instead of its HKCU uninstall key
#   FLEET_WIN_APP_CTL       a command run as `<cmd> start|close|running` instead of the app itself
#   FLEET_WIN_APP_EXE       instead of the installed app's program file
#   FLEET_WIN_WINDOWS       a command run as `<cmd> list` (process ids with a window) and `<cmd> min <id>`
#   FLEET_WIN_METRICS       a file holding the answer Ubuntu saved in HKCU\Software\Canonical\Ubuntu
#   FLEET_WIN_CURL          instead of curl.exe; FLEET_WIN_LISTEN a command printing the Windows listen addresses
#   FLEET_WIN_HUB_WAIT, FLEET_WIN_CLOSE_WAIT seconds: for the hub to answer (90), with the app closed (120)
#   FLEET_KIT_REF           the kit ref to fetch from (default: the newest release tag, else main); also handed to
#                           bootstrap.sh inside Linux. FLEET_KIT_RAW: the whole raw base URL (tests)

Set-StrictMode -Version 2.0
$ErrorActionPreference = 'Stop'

function Get-Seam([string]$name, [string]$default) {
  $v = [Environment]::GetEnvironmentVariable($name)
  if ([string]::IsNullOrEmpty($v)) { return $default } else { return $v }
}

# Windows PowerShell 5.1 on an older .NET may still offer only TLS 1.0/1.1, which GitHub refuses
try { [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12 } catch { }
$script:Wsl = Get-Seam 'FLEET_WIN_WSL' 'wsl.exe'
$script:HomeDir = Get-Seam 'FLEET_WIN_HOME' $env:USERPROFILE
$script:LocalDir = Get-Seam 'FLEET_WIN_LOCALAPPDATA' $env:LOCALAPPDATA
$script:StateDir = if ($script:LocalDir) { Join-Path $script:LocalDir 'fleet-bootstrap' } else { '' }
$script:Raw = ''
$script:KitRef = ''
$script:Bad = 0
$script:Dry = [bool]$DryRun
$script:Log = New-Object 'Collections.Generic.List[string]'      # every line on screen, for the report
$script:Checks = New-Object 'Collections.Generic.List[string]'   # PASS, FAIL and SKIP lines
$script:Facts = [ordered]@{}                                      # versions, for the report
$script:LinuxLog = ''                                             # the end of a failed Linux step's output
$script:User = ''
$script:NewDistro = $false
$script:WindowsBefore = $null                                     # process ids with a window before the checks
$script:MetricsOpen = $false                                      # Ubuntu will still ask its own question
$script:ResumeKept = $false                                       # the setup reopens by itself after a restart
$script:AppApi = Get-Seam 'FLEET_WIN_APP_API' 'https://api.github.com/repos/sblattj/tmux-agent-fleet-kit'
$script:AppMin = [version](Get-Seam 'FLEET_WIN_APP_MIN' '0.2.0')  # 0.1.0 cannot find a fleet in WSL
$script:ReportName = 'fleet-setup-report.txt'
$script:Browsers = [ordered]@{
  edge    = @{ Name = 'Microsoft Edge'; Paths = @('Microsoft\Edge\Application\msedge.exe') }
  chrome  = @{ Name = 'Google Chrome'; Paths = @('Google\Chrome\Application\chrome.exe') }
  brave   = @{ Name = 'Brave'; Paths = @('BraveSoftware\Brave-Browser\Application\brave.exe') }
  vivaldi = @{ Name = 'Vivaldi'; Paths = @('Vivaldi\Application\vivaldi.exe') }
}
# WSL prints UTF-16 unless told otherwise; this makes its list output plain text.
$env:WSL_UTF8 = '1'

# Windows' own calls for the console and for minimizing a window. Without them the setup works, only less tidily.
$script:Native = $false
if ($env:OS -eq 'Windows_NT') {
  try {
    if (-not ('FleetSetup.Native' -as [type])) {
      Add-Type -Namespace FleetSetup -Name Native -MemberDefinition @'
[DllImport("kernel32.dll")] public static extern IntPtr GetStdHandle(int n);
[DllImport("kernel32.dll")] public static extern bool GetConsoleMode(IntPtr h, out uint m);
[DllImport("kernel32.dll")] public static extern bool SetConsoleMode(IntPtr h, uint m);
[DllImport("user32.dll")] public static extern bool ShowWindowAsync(IntPtr h, int how);
'@
    }
    $script:Native = $true
  } catch { }
}
function Repair-Console {
  # wsl.exe can leave the console in a mode where a new line keeps its column (DISABLE_NEWLINE_AUTO_RETURN, 8), so
  # each later line starts where the last one ended. Take that one flag off again.
  if (-not $script:Native) { return }
  try {
    $h = [FleetSetup.Native]::GetStdHandle(-11); $m = [uint32]0
    if ([FleetSetup.Native]::GetConsoleMode($h, [ref]$m) -and ($m -band 8)) { $null = [FleetSetup.Native]::SetConsoleMode($h, [uint32]($m -bxor 8)) }
  } catch { }
}
function Say([string]$t) { Repair-Console; Write-Host $t; $script:Log.Add($t) }
function Step([string]$t) { Say "==> $t" }
function Ok([string]$t) { Say "    ok: $t" }
function Plan([string]$t) { Say "    [dry-run] would $t" }
function Warn([string]$t) { Say "    warn: $t" }
function Fail([string]$t) { Say "FAIL $t"; $script:Bad = 1 }
function Check([string]$verdict, [string]$name, [string]$detail) {
  # verdict: PASS, FAIL or SKIP (not looked at; never a pass)
  $l = "$verdict  $name"; if ($detail) { $l += " ($detail)" }
  Say "    $l"; $script:Checks.Add($l)
  if ($verdict -eq 'FAIL') { $script:Bad = 1 }
}

function ConvertTo-ArgLine([string[]]$argv) {
  # One command line from a list, quoted by the Windows rules every exe (and .NET on Linux and macOS) splits it by.
  $parts = foreach ($a in $argv) {
    $a = [string]$a
    if ($a -ne '' -and $a -notmatch '[\s"]') { $a }
    else { '"' + (($a -replace '(\\*)"', '$1$1\"') -replace '(\\+)$', '$1$1') + '"' }
  }
  return ($parts -join ' ')
}

function Invoke-Console([string]$exe, [string[]]$argv) {
  # Runs a command on this console and returns only its exit code. A plain `& exe` inside a function hands the
  # command's output to the caller as part of the function's result: on screen nothing, and the exit code becomes
  # an array. Here the command writes straight to the window, so its progress and its questions reach the person.
  $sp = @{ FilePath = $exe; NoNewWindow = $true; PassThru = $true }
  $line = ConvertTo-ArgLine $argv
  if ($line) { $sp.ArgumentList = $line }
  try { $p = Start-Process @sp } catch { Say "    could not run ${exe}: $($_.Exception.Message)"; return 127 }
  $null = $p.Handle  # Windows PowerShell 5.1 forgets the exit code unless the handle is opened before the exit
  $p.WaitForExit()
  $c = $p.ExitCode
  if ($null -eq $c) { $c = 0 }
  return [int]$c
}

function Find-Git([string]$cmd) {
  # Git's path, or ''. A window opened before Git was installed does not have it on its PATH, so look on disk too.
  $c = Get-Command $cmd -ErrorAction SilentlyContinue
  if ($c) { return [string]$c.Source }
  $dirs = @()
  if ($script:LocalDir) { $dirs += (Join-Path $script:LocalDir 'Programs\Git\cmd') }
  if ($env:ProgramFiles) { $dirs += (Join-Path $env:ProgramFiles 'Git\cmd') }
  foreach ($scope in @('User', 'Machine')) {
    $dirs += @(([string][Environment]::GetEnvironmentVariable('Path', $scope)).Split(';') | Where-Object { $_.Trim() })
  }
  foreach ($d in $dirs) {
    try { $f = [IO.Path]::Combine($d.Trim().Trim('"'), 'git.exe'); if (Test-Path -LiteralPath $f) { return $f } } catch { }  # a PATH can hold anything
  }
  return ''
}

function Add-UserPath([string]$dir) {
  # Puts a folder on this Windows user's PATH, once; returns $true when it was added. The registry value is read
  # unexpanded and keeps its kind, so entries like %USERPROFILE%\x stay as they are.
  $seam = Get-Seam 'FLEET_WIN_USERPATH' ''
  $key = $null; $kind = 'ExpandString'
  if ($seam) { $cur = if (Test-Path -LiteralPath $seam) { [IO.File]::ReadAllText($seam).Trim() } else { '' } }
  else {
    $key = [Microsoft.Win32.Registry]::CurrentUser.CreateSubKey('Environment')
    $cur = [string]$key.GetValue('Path', '', [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
    if (@($key.GetValueNames()) -contains 'Path') { $kind = $key.GetValueKind('Path') }
  }
  try {
    foreach ($p in $cur.Split(';')) {
      if ([Environment]::ExpandEnvironmentVariables($p.Trim()).TrimEnd('\', '/') -eq $dir.TrimEnd('\', '/')) { return $false }
    }
    $new = if ($cur.Trim(';')) { $cur.TrimEnd(';') + ';' + $dir } else { $dir }
    if ($seam) { [IO.File]::WriteAllText($seam, $new); return $true }
    $key.SetValue('Path', $new, $kind)
  } finally { if ($key) { $key.Close() } }
  # removing a variable that does not exist changes nothing, and Windows then tells open programs to read PATH again
  [Environment]::SetEnvironmentVariable('FLEET_PATH_REFRESH', $null, 'User')
  return $true
}

function Invoke-Wsl {
  # Runs wsl with the args; returns @{ Code; Out } with the output as one NUL-free string.
  param([string[]]$WslArgs)
  $out = ''
  $code = 1
  try {
    $out = (& $script:Wsl @WslArgs 2>&1 | Out-String)
    $code = $LASTEXITCODE
  } catch {
    $out = $_.Exception.Message
    $code = 127
  }
  if ($null -eq $code) { $code = 0 }
  return @{ Code = [int]$code; Out = ($out -replace "`0", '').Trim() }
}

function ConvertTo-B64([string]$text) {
  $text = $text -replace "`r`n", "`n"
  return [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($text))
}

function Get-WslBashArgs {
  # wsl args that run a bash script as the given Linux user (root when empty). The script travels base64-encoded,
  # so no Windows quoting or CRLF ever reaches bash, and it runs from a file so its stdin stays the console.
  param([string]$User, [string]$Script, [switch]$Login)
  $b64 = ConvertTo-B64 $Script
  $l = if ($Login) { ' -l' } else { '' }
  $cmd = 'f=$(mktemp)&&echo ' + $b64 + '|base64 -d>$f&&bash' + $l + ' $f;r=$?;rm -f $f;exit $r'
  $a = @('-d', $Distro)
  if ($User) { $a += @('-u', $User) }
  $a += @('-e', 'bash', '-c', $cmd)
  return ,$a
}

function Invoke-WslBash {
  param([string]$User, [string]$Script, [switch]$Login)
  $a = Get-WslBashArgs -User $User -Script $Script -Login:$Login
  $c = Invoke-Console $script:Wsl $a
  return [int]$c
}

function Invoke-Schtasks([string[]]$TaskArgs) {
  # @{ Code; Out }, like Invoke-Wsl. Only the exit code is read: the messages are in the PC's own language.
  $out = ''
  $code = 1
  try {
    $out = (& (Get-Seam 'FLEET_WIN_SCHTASKS' 'schtasks.exe') @TaskArgs 2>&1 | Out-String)
    $code = $LASTEXITCODE
  } catch { $out = $_.Exception.Message }
  if ($null -eq $code) { $code = 1 }
  return @{ Code = [int]$code; Out = $out.Trim() }
}

$script:SignInStart = $false
function Register-SignInStart {
  # Issue #1028: after a restart nothing in Linux runs until something in Windows starts it. One task for this user, at
  # their own sign-in, as a normal user: Windows lets a person without admin rights register exactly that. A trigger
  # that names nobody (schtasks /SC ONLOGON) needs admin, so the task is given as a file that names the user by id.
  # The file is kept: it tells a PC that never had the task from one whose owner removed it.
  $name = "FleetStartAtSignIn-$env:USERNAME"
  $remove = "schtasks /Delete /TN $(ConvertTo-ArgLine @($name)) /F"
  $v = Get-FwValues (Invoke-WslRead $script:User @'
# fleet-probe sign-in
f=$(command -v fleet)
echo "FW fleet=$f"
if "$f" start --help 2>/dev/null | grep -q -- --at-sign-in; then echo "FW atsignin=1"; fi
'@).Out
  if (-not $v.ContainsKey('atsignin') -or $v['atsignin'] -ne '1' -or -not $v['fleet']) {
    Warn "the fleet in $Distro cannot start by itself at sign-in yet (no fleet command there, or its kit is older than this setup). Paste the same line again after a kit update"
    return
  }
  $sid = Get-Seam 'FLEET_WIN_SID' ''
  if (-not $sid) { $sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value }
  $wslExe = $script:Wsl
  if ($wslExe -eq 'wsl.exe') { $wslExe = Join-Path $env:SystemRoot 'System32\wsl.exe' }
  # conhost --headless: a console program started by Task Scheduler would open a window otherwise
  $line = '--headless ' + (ConvertTo-ArgLine @($wslExe, '-d', $Distro, '-u', $script:User, '-e', 'bash', '-l', $v['fleet'], 'start', '--at-sign-in'))
  $xml = @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>Starts the fleet's desks and relay in $([Security.SecurityElement]::Escape($Distro)) when you sign in. Made by the fleet's Windows setup.</Description>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <UserId>$sid</UserId>
      <Delay>PT15S</Delay>
    </LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>$sid</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>%SystemRoot%\System32\conhost.exe</Command>
      <Arguments>$([Security.SecurityElement]::Escape($line))</Arguments>
    </Exec>
  </Actions>
</Task>
"@
  $xml = ($xml -replace "`r`n", "`n") -replace "`n", "`r`n"
  $kept = Join-Path $script:StateDir 'start-at-sign-in.xml'
  $had = Test-Path -LiteralPath $kept
  $q = Invoke-Schtasks @('/Query', '/TN', $name, '/XML')
  $there = $q.Code -eq 0
  if (-not $StartAtSignIn) {
    if ($there -and $q.Out -match '<Enabled>\s*false\s*</Enabled>') { Ok "the start at sign-in is disabled in Task Scheduler: left that way"; return }
    if (-not $there -and $had) {
      Ok "you removed the start at sign-in: left that way. To have it back, run this setup with -StartAtSignIn"
      return
    }
    if ($there -and $had -and [IO.File]::ReadAllText($kept) -ceq $xml) { $script:SignInStart = $true; Ok "the desks and the relay start by themselves when you sign in to Windows"; return }
  }
  New-Item -ItemType Directory -Force -Path $script:StateDir | Out-Null
  $new = "$kept.new"
  [IO.File]::WriteAllText($new, $xml, (New-Object Text.UnicodeEncoding($false, $true)))  # Task Scheduler wants UTF-16
  $c = Invoke-Schtasks @('/Create', '/F', '/TN', $name, '/XML', $new)
  if ($c.Code -ne 0) {
    Remove-Item -Force -LiteralPath $new
    Warn "Windows did not accept the start at sign-in, so after a restart type fleet start in $Distro yourself. It said: $($c.Out)"
    return
  }
  Move-Item -Force -LiteralPath $new -Destination $kept
  $script:SignInStart = $true
  Ok "from now on the desks and the relay start by themselves when you sign in to Windows"
  Say "    To turn that off: $remove"
}

function Get-WindowsBuild {
  $b = Get-Seam 'FLEET_WIN_BUILD' ''
  if ($b) { return [int]$b }
  return [int][Environment]::OSVersion.Version.Build
}

function Test-Interactive { return [bool]$Ask -and [Environment]::UserInteractive -and -not [Console]::IsInputRedirected }

function Read-Answer([string]$prompt, [string]$default) {
  if (-not (Test-Interactive)) { return $default }
  $a = Read-Host "    $prompt [$default]"
  if ([string]::IsNullOrWhiteSpace($a)) { return $default }
  return $a.Trim()
}

function Get-WslState {
  # @{ Installed; Distros = @(names); Versions = @{ name = 1|2 } }
  $s = @{ Installed = $false; Distros = @(); Versions = @{} }
  $st = Invoke-Wsl @('--status')
  if ($st.Code -ne 0) { return $s }
  $s.Installed = $true
  $l = Invoke-Wsl @('-l', '-v')
  if ($l.Code -eq 0) {
    foreach ($line in ($l.Out -split "`r?`n")) {
      $t = $line.Trim().TrimStart('*').Trim()
      if ($t -match '^(\S+)\s+\S+\s+([12])$' -and $Matches[1] -ne 'NAME') {
        $s.Distros += $Matches[1]; $s.Versions[$Matches[1]] = [int]$Matches[2]
      }
    }
  }
  return $s
}

function Test-RestartPending {
  # Windows' servicing stack sets this key when an optional component (the WSL feature) waits for a restart.
  $f = Get-Seam 'FLEET_WIN_RESTART_PENDING' ''
  if ($f) { return (Test-Path -LiteralPath $f) }
  return (Test-Path 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Component Based Servicing\RebootPending')
}

function Request-Restart([hashtable]$bound) {
  $kept = $false
  try { $kept = Register-Resume $bound }
  catch { $script:Log.Add("    the resume after the restart could not be arranged: $($_.Exception.Message)") }
  $script:ResumeKept = $kept
  Say ""
  if ($kept) {
    Say "==> restart Windows now (Start menu, Power, Restart). After you sign in again this setup opens and carries on by itself."
    Say "    If it has not opened after a minute, open PowerShell and paste the same line again: it picks up where it stopped."
  } else {
    Say "==> restart Windows now (Start menu, Power, Restart). This setup could not arrange to open by itself afterwards, so"
    Say "    after you sign in again, open PowerShell and paste the same line again: it picks up where it stopped."
  }
  return 3
}

function Set-ResumeCommand([string]$cmd) {
  # Registers the command for the next sign-in and reads it back for a few seconds: seen on a real Windows, the entry
  # was written and gone moments later. Written again when that happens; $true only when it stayed.
  $file = Get-Seam 'FLEET_WIN_RUNONCE' ''
  $wait = [double]::Parse((Get-Seam 'FLEET_WIN_RUNONCE_WAIT' '5'), [Globalization.CultureInfo]::InvariantCulture)
  $key = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\RunOnce'
  foreach ($try in 1..3) {
    $there = $false
    try {
      if ($file) { Set-Content -Path $file -Value $cmd }
      else {
        # only when it is missing: New-Item -Force on a key that exists empties it, and other programs' entries live there
        if (-not (Test-Path $key)) { New-Item -Force -Path $key | Out-Null }
        Set-ItemProperty -Path $key -Name 'FleetBootstrap' -Value $cmd
      }
      $until = [DateTime]::UtcNow.AddSeconds($wait)
      do {
        Start-Sleep -Milliseconds 200
        if ($file) { $now = (@(Get-Content -Path $file) -join "`n") } else { $now = [string](Get-ItemProperty -Path $key -Name 'FleetBootstrap').FleetBootstrap }
        $there = ($now -eq $cmd)
      } while ($there -and [DateTime]::UtcNow -lt $until)
    } catch { $there = $false }  # the value is gone, or could not be written
    if ($there) { return $true }
    $script:Log.Add("    the entry that reopens this setup was gone after a moment (try $try)")
  }
  return $false
}

function Register-Resume([hashtable]$bound) {
  # The command that reruns this script after the restart, with the same options.
  $copy = Join-Path $script:StateDir 'bootstrap.ps1'
  New-Item -ItemType Directory -Force -Path $script:StateDir | Out-Null
  if ($PSCommandPath) {
    if ($PSCommandPath -ne $copy) { Copy-Item -Force $PSCommandPath $copy }
  } else {
    $url = Get-Seam 'FLEET_WIN_STARTER_URL' ($script:Raw + '/install/windows/bootstrap.ps1')
    Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile $copy
  }
  $argv = @()
  foreach ($k in $bound.Keys) {
    $v = $bound[$k]
    if ($v -is [switch] -or $v -is [bool]) { if ($v) { $argv += "-$k" } }
    elseif ($v -is [array]) { $argv += "-$k"; $argv += (($v | ForEach-Object { "'" + ($_ -replace "'", "''") + "'" }) -join ',') }
    else { $argv += "-$k"; $argv += ("'" + ([string]$v -replace "'", "''") + "'") }
  }
  # The options go in a small resume.ps1 beside the copy: a RunOnce command line may hold only 260 characters,
  # and a call (&) inside a script keeps an array option (-BootstrapArgs) a list, where -File would join it.
  $line = "& '" + ($copy -replace "'", "''") + "'"
  if ($argv.Count) { $line += ' ' + ($argv -join ' ') }
  # The same kit scripts after the restart: the source this run resolved, not a release tagged in between.
  $pin = ''
  foreach ($kv in @(@('FLEET_KIT_RAW', (Get-Seam 'FLEET_KIT_RAW' '')), @('FLEET_KIT_REF', $script:KitRef))) {
    if ($kv[1]) { $pin += '$env:' + $kv[0] + " = '" + ($kv[1] -replace "'", "''") + "'`r`n" }
  }
  $resume = Join-Path $script:StateDir 'resume.ps1'
  [IO.File]::WriteAllText($resume, "# written by bootstrap.ps1: reruns it after the restart with the same options`r`n$pin$line`r`nexit `$LASTEXITCODE`r`n", (New-Object Text.ASCIIEncoding))
  $cmd = 'powershell.exe -NoProfile -ExecutionPolicy Bypass -NoExit -File "' + $resume + '"'
  return (Set-ResumeCommand $cmd)
}

function Invoke-Elevated([string]$exe, [string[]]$exeArgs) {
  $seam = Get-Seam 'FLEET_WIN_ELEVATE' ''
  if ($seam) { return (Invoke-Console $seam (@($exe) + $exeArgs)) }
  # Already elevated (an administrator shell, or an admin's ssh session, which has no desktop for a prompt): run it here.
  $admin = $false
  try { $admin = (New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator) } catch { }
  if ($admin) { return (Invoke-Console $exe $exeArgs) }
  try { $p = Start-Process -FilePath $exe -ArgumentList $exeArgs -Verb RunAs -Wait -PassThru }
  catch { Say "    the admin prompt was refused or could not open: $($_.Exception.Message)"; return 1 }
  return [int]$p.ExitCode
}

function Find-Browsers {
  $roots = @()
  $seam = Get-Seam 'FLEET_WIN_BROWSER_ROOTS' ''
  if ($seam) { $roots = $seam -split ';' | Where-Object { $_ } }
  else {
    foreach ($v in @('ProgramFiles', 'ProgramFiles(x86)', 'LOCALAPPDATA')) {
      $p = [Environment]::GetEnvironmentVariable($v); if ($p) { $roots += $p }
    }
  }
  $found = [ordered]@{}
  foreach ($k in $script:Browsers.Keys) {
    foreach ($r in $roots) {
      foreach ($rel in $script:Browsers[$k].Paths) {
        $p = Join-Path $r $rel
        if (-not $found.Contains($k) -and (Test-Path -LiteralPath $p)) { $found[$k] = $p }
      }
    }
  }
  return $found
}

function Set-WslConfigMirrored {
  # Returns 'same', 'changed', 'other' (another networkingMode is kept) or 'would'.
  $path = Join-Path $script:HomeDir '.wslconfig'
  $text = if (Test-Path -LiteralPath $path) { [IO.File]::ReadAllText($path) } else { '' }
  $nl = if ($text -match "`r`n") { "`r`n" } elseif ($text) { "`n" } else { "`r`n" }
  $lines = New-Object 'Collections.Generic.List[string]'
  if ($text) { $lines.AddRange([string[]]($text -split "`r?`n")) }
  $section = ''; $wsl2At = -1
  for ($i = 0; $i -lt $lines.Count; $i++) {
    $t = $lines[$i].Trim()
    if ($t -match '^\[(.+)\]$') { $section = $Matches[1].Trim().ToLower(); if ($section -eq 'wsl2') { $wsl2At = $i } ; continue }
    if ($section -eq 'wsl2' -and $t -match '^networkingMode\s*=\s*(\S+)') {
      if ($Matches[1].ToLower() -eq 'mirrored') { return 'same' } else { return 'other' }
    }
  }
  if ($script:Dry) { return 'would' }
  if ($wsl2At -ge 0) { $lines.Insert($wsl2At + 1, 'networkingMode=mirrored') }
  else {
    while ($lines.Count -gt 0 -and $lines[$lines.Count - 1] -eq '') { $lines.RemoveAt($lines.Count - 1) }
    if ($lines.Count -gt 0) { $lines.Add('') }
    $lines.Add('[wsl2]'); $lines.Add('networkingMode=mirrored')
  }
  $out = ($lines -join $nl)
  if (-not $out.EndsWith($nl)) { $out += $nl }
  [IO.File]::WriteAllText($path, $out, (New-Object Text.UTF8Encoding($false)))
  return 'changed'
}

function Resolve-KitRaw {
  # The raw base the Linux scripts come from: FLEET_KIT_RAW, else FLEET_KIT_REF, else the newest release tag, else main.
  $raw = Get-Seam 'FLEET_KIT_RAW' ''
  if ($raw) { $script:Raw = $raw.TrimEnd('/'); return }
  $ref = Get-Seam 'FLEET_KIT_REF' ''
  if (-not $ref) {
    try {
      $rel = Invoke-RestMethod -UseBasicParsing -TimeoutSec 20 -Uri 'https://api.github.com/repos/sblattj/tmux-agent-fleet-kit/releases/latest'
      if ([string]$rel.tag_name -match '^v\d+\.\d+\.\d+$') { $ref = [string]$rel.tag_name }
    } catch { }
  }
  if (-not $ref) { $ref = 'main'; Warn "no release tag found; using the kit's main branch" }
  $script:KitRef = $ref
  $script:Raw = 'https://raw.githubusercontent.com/sblattj/tmux-agent-fleet-kit/' + $ref
}

function Get-LinuxUserSuggestion {
  $n = ([string]$env:USERNAME).ToLower() -replace '[^a-z0-9_-]', ''
  if ($n -notmatch '^[a-z_][a-z0-9_-]{0,31}$' -or $n -eq 'root') { $n = 'fleet' }
  return $n
}

function Invoke-FleetWindowsBootstrap([hashtable]$bound) {
  if ($Ask -and $Yes) { Say "ERROR: -Ask and -Yes cannot go together"; return 2 }
  if ($Port -lt 1 -or $Port -gt 65535) { Say "ERROR: -Port must be 1..65535"; return 2 }
  if ($Distro -notmatch '^[A-Za-z0-9._-]+$') { Say "ERROR: -Distro holds characters a distribution name cannot have"; return 2 }
  if ($Browser -and -not $script:Browsers.Contains($Browser.ToLower())) {
    Say ("ERROR: -Browser must be one of " + ($script:Browsers.Keys -join ', ')); return 2
  }
  if ($LinuxUser -and $LinuxUser -notmatch '^[a-z_][a-z0-9_-]{0,31}$') {
    Say "ERROR: -LinuxUser must be lower case letters, digits, _ or -, starting with a letter"; return 2
  }
  foreach ($a in $BootstrapArgs) { if ($a -match "[`r`n`0`"]") { Say "ERROR: -BootstrapArgs holds a line break or a double quote"; return 2 } }
  if (-not $script:HomeDir -or -not $script:LocalDir) { Say "ERROR: USERPROFILE or LOCALAPPDATA is not set"; return 1 }
  Show-Intro
  if ($script:Dry) { Say "==> dry run: every step is printed, nothing is changed" }
  Resolve-KitRaw
  Say "==> kit scripts from $script:Raw"
  $ver = if ($Wsl1) { 1 } else { 2 }

  # ---- 1. windows
  Step "1/10 windows"
  $build = Get-WindowsBuild
  $arch = [string]$env:PROCESSOR_ARCHITECTURE
  Ok "Windows build $build$(if ($arch) { ", $arch" })"
  $script:Facts['Windows build'] = "$build$(if ($arch) { " $arch" })"
  $script:Facts['Kit source'] = $(if ($script:KitRef) { $script:KitRef } else { 'custom' })
  if ($build -lt 19041) { Fail "WSL needs Windows 10 version 2004 (build 19041) or newer; update Windows first"; return 1 }
  $mirrorOk = $build -ge 22621
  if ($ver -eq 2 -and -not $mirrorOk) {
    Warn "WSL 2 on this build cannot share localhost with Windows (needs Windows 11 22H2, build 22621): Linux will not reach the browser's debug port. Update Windows, or rerun with -Wsl1"
  }

  # ---- 2. wsl
  Step "2/10 wsl"
  $state = Get-WslState
  $justInstalled = $false
  if ($state.Installed) { Ok "WSL is installed" }
  elseif ($script:Dry) {
    $x = if ($Wsl1) { ' --enable-wsl1' } else { '' }
    Plan "run (admin prompt): $script:Wsl --install --no-distribution$x"
    Plan "register this script to run again after the restart (HKCU RunOnce), then ask you to restart Windows"
  } else {
    $wa = @('--install', '--no-distribution'); if ($Wsl1) { $wa += '--enable-wsl1' }
    Say "    Windows now asks for permission to install WSL (its Linux part): choose Yes"
    Say "    running (admin prompt): $script:Wsl $($wa -join ' ')"
    $rc = Invoke-Elevated $script:Wsl $wa
    if ($rc -ne 0 -and $rc -ne 3010 -and $rc -ne 1641) { Fail "Windows did not install WSL (exit $rc). If you chose No when Windows asked for permission, run this again and choose Yes"; return 1 }
    $justInstalled = $true
    $state = Get-WslState
    if (-not $state.Installed) { return (Request-Restart $bound) }
    Ok "WSL is installed"
  }
  if ($script:Dry) { Plan "run: $script:Wsl --set-default-version $ver" }
  elseif ($state.Installed) {
    # Right after the install, wsl --status already answers, but nothing else works until Windows restarts:
    # a failed --set-default-version then means "restart", not "broken".
    $d = Invoke-Wsl @('--set-default-version', "$ver")
    # -Wsl1 on a PC whose WSL came without WSL 1 (a plain run first): Windows has to turn that part on. Asked once only.
    $asked1 = Join-Path $script:StateDir 'wsl1-asked'
    if ($d.Code -ne 0 -and $Wsl1 -and -not $justInstalled -and -not (Test-RestartPending) -and -not (Test-Path -LiteralPath $asked1)) {
      $wa = @('--install', '--no-distribution', '--enable-wsl1')
      Say "    Windows now asks for permission to turn on WSL 1: choose Yes"
      Say "    running (admin prompt): $script:Wsl $($wa -join ' ')"
      $rc = Invoke-Elevated $script:Wsl $wa
      if ($rc -ne 0 -and $rc -ne 3010 -and $rc -ne 1641) { Fail "Windows did not turn on WSL 1 (exit $rc). If you chose No when Windows asked for permission, run this again and choose Yes"; return 1 }
      New-Item -ItemType Directory -Force -Path $script:StateDir | Out-Null
      [IO.File]::WriteAllText($asked1, "bootstrap.ps1 turned on WSL 1 here once`r`n")
      $justInstalled = $true
      $d = Invoke-Wsl @('--set-default-version', "$ver")
    }
    if ($d.Code -eq 0) {
      Ok "new distributions use WSL $ver"
      # it can also answer while the Linux part still waits for the restart; then no distribution installs
      if ($justInstalled -and (Test-RestartPending)) { return (Request-Restart $bound) }
    }
    elseif ($justInstalled -or (Test-RestartPending)) { return (Request-Restart $bound) }
    else { Warn "wsl --set-default-version $ver failed: $(Format-WslText $d.Out)" }
  }

  # ---- 3. distro
  Step "3/10 distro: $Distro"
  $have = $state.Installed -and ($state.Distros -contains $Distro)
  $user = ''
  if ($have) {
    $dv = $state.Versions[$Distro]
    Ok "$Distro is installed (WSL $dv)"
    if ($dv -ne $ver) { Warn "$Distro runs on WSL $dv; asked for $ver. Not converted (wsl --set-version $Distro $ver does it; it can take a while)"; $ver = $dv }
    $who = Invoke-Wsl @('-d', $Distro, '-e', 'id', '-un')
    if ($who.Code -eq 0) { $user = ($who.Out -split "`r?`n")[-1].Trim() }
  } elseif ($script:Dry) {
    Plan "run: $script:Wsl --install -d $Distro --no-launch --version $ver"
  } else {
    Say "    downloading and installing $Distro; this can take several minutes with nothing moving on screen"
    Say "    running: $script:Wsl --install -d $Distro --no-launch --version $ver"
    $r = Invoke-Wsl @('--install', '-d', $Distro, '--no-launch', '--version', "$ver")
    $state = Get-WslState
    if (-not ($state.Distros -contains $Distro)) {
      $r2 = Invoke-Wsl @('-d', $Distro, '-u', 'root', '-e', 'true')
      $state = Get-WslState
    }
    if (-not ($state.Distros -contains $Distro)) {
      if (Test-RestartPending) {
        Say "    $Distro cannot install before Windows restarts. WSL said: $(Format-WslText $r.Out)"
        return (Request-Restart $bound)
      }
      $h = Get-WslHint "$($r.Out) $($r2.Out)"
      Fail "$Distro did not install.$(if ($h) { " $h" })"
      Say "    WSL said: $(Format-WslText "$($r.Out)`n$($r2.Out)")"
      return 1
    }
    Ok "$Distro installed (WSL $($state.Versions[$Distro]))"
    $user = 'root'
    $script:NewDistro = $true
  }
  if ($user -and $user -ne 'root') { Ok "Linux user: $user (the default user of $Distro)" }
  else {
    $want = if ($LinuxUser) { $LinuxUser } else { Read-Answer "Your Linux user name" (Get-LinuxUserSuggestion) }
    $script:User = $want  # the report takes it out, also when the next lines stop here
    if ($want -notmatch '^[a-z_][a-z0-9_-]{0,31}$' -or $want -eq 'root') { Fail "'$want' is not a Linux user name (lower case letters, digits, _ or -)"; return 1 }
    if ($script:Dry) {
      Plan "create the Linux user $want in $Distro (useradd -m -G sudo$(if ($Ask) { ', then Linux asks for its password' } else { ', no password' })) and make it the default user (/etc/wsl.conf)"
    } else {
      $mk = @"
set -e
id -u '$want' >/dev/null 2>&1 || useradd -m -s /bin/bash -G sudo '$want'
touch /etc/wsl.conf
if grep -q '^\[user\]' /etc/wsl.conf; then
  if grep -q '^default=' /etc/wsl.conf; then sed -i 's/^default=.*/default=$want/' /etc/wsl.conf; else sed -i 's/^\[user\]/[user]\ndefault=$want/' /etc/wsl.conf; fi
else
  printf '\n[user]\ndefault=%s\n' '$want' >> /etc/wsl.conf
fi
"@
      if ((Invoke-WslBash -User 'root' -Script $mk) -ne 0) { Fail "could not create the Linux user $want"; return 1 }
      if ($Ask) { Say "    Linux asks for a password for $want (it is the one sudo asks for later):" }
      if ($Ask -and (Invoke-Console $script:Wsl @('-d', $Distro, '-u', 'root', '-e', 'passwd', $want)) -ne 0) { Warn "no password set; set one later in Linux with: sudo passwd $want" }
      Invoke-Wsl @('--terminate', $Distro) | Out-Null
      Ok "Linux user: $want (default user of $Distro)"
    }
    $user = $want
  }
  $script:User = $user
  if (-not $script:Dry) { Set-UbuntuMetricsOff $user }

  # ---- 4. network
  Step "4/10 network: Linux reaches Windows on 127.0.0.1"
  if ($ver -eq 1) { Ok "WSL 1 shares localhost with Windows; nothing to set" }
  elseif (-not $mirrorOk) { Warn "skipped: this Windows build has no mirrored networking (see step 1)" }
  else {
    $m = Set-WslConfigMirrored
    switch ($m) {
      'same' { Ok "networkingMode=mirrored already in $(Join-Path $script:HomeDir '.wslconfig')" }
      'other' { Warn "$(Join-Path $script:HomeDir '.wslconfig') sets another networkingMode; kept. Linux may not reach the browser on 127.0.0.1" }
      'would' { Plan "add networkingMode=mirrored under [wsl2] in $(Join-Path $script:HomeDir '.wslconfig'), then $script:Wsl --shutdown (stops running Linux sessions) so it takes effect" }
      'changed' {
        Ok "networkingMode=mirrored added to $(Join-Path $script:HomeDir '.wslconfig')"
        Say "    running: $script:Wsl --shutdown (so the new setting takes effect)"
        Invoke-Wsl @('--shutdown') | Out-Null
      }
    }
  }

  # ---- 5. browser
  $launcher = Join-Path $script:StateDir 'fleet-cdp-browser.cmd'
  $cdp = "http://127.0.0.1:$Port"
  $pick = ''
  if ($NoBrowser) { Step "5/10 browser: skipped (-NoBrowser)" }
  else {
    Step "5/10 browser: the one the fleet drives over its debug port"
    $found = Find-Browsers
    $pick = $Browser.ToLower()
    if (-not $pick) {
      $names = @($found.Keys)
      if ($names.Count -eq 0) { $pick = 'edge' }
      elseif ($names.Count -eq 1 -or -not (Test-Interactive)) { $pick = $names[0] }
      else {
        for ($i = 0; $i -lt $names.Count; $i++) { Say ("      {0}) {1}" -f ($i + 1), $script:Browsers[$names[$i]].Name) }
        $a = Read-Answer "Browser for the fleet (number)" '1'
        $n = 0; if ([int]::TryParse($a, [ref]$n) -and $n -ge 1 -and $n -le $names.Count) { $pick = $names[$n - 1] } else { $pick = $names[0] }
      }
    }
    $info = $script:Browsers[$pick]
    if (-not $found.Contains($pick)) { Fail "$($info.Name) is not installed; install it, or rerun with -Browser one of: $(@($found.Keys) -join ', ')" }
    else {
      $exe = $found[$pick]
      $flags = "--remote-debugging-port=$Port --remote-debugging-address=127.0.0.1"
      # the profile cdp-toolkit's own launcher (cdp browser-launch) uses, so both share one profile and its sign-ins
      $profileDir = Join-Path (Join-Path $script:LocalDir 'cdp-toolkit') "$pick-profile"
      $flags += ' --user-data-dir="' + $profileDir + '"'
      $body = "@echo off`r`nrem fleet-cdp-browser: $($info.Name) with its debug port for the fleet (tmux-agent-fleet-kit)`r`nstart `"`" `"$exe`" $flags %*`r`n"
      $cur = if (Test-Path -LiteralPath $launcher) { [IO.File]::ReadAllText($launcher) } else { $null }
      if ($cur -eq $body) { Ok "launcher $launcher ($($info.Name), port $Port)" }
      elseif ($script:Dry) { Plan "write ${launcher}: starts $($info.Name) with --remote-debugging-port=$Port and the fleet's own profile ($profileDir)"; Plan "add the Start menu shortcut 'Fleet CDP browser'" }
      else {
        New-Item -ItemType Directory -Force -Path $script:StateDir | Out-Null
        [IO.File]::WriteAllText($launcher, $body, (New-Object Text.ASCIIEncoding))
        Ok "launcher $launcher ($($info.Name), port $Port)"
        try {
          $sm = Join-Path ([Environment]::GetFolderPath('Programs')) 'Fleet CDP browser.lnk'
          $ws = New-Object -ComObject WScript.Shell
          $lnk = $ws.CreateShortcut($sm); $lnk.TargetPath = $launcher; $lnk.Save()
          Ok "Start menu shortcut: Fleet CDP browser"
        } catch { Warn "no Start menu shortcut ($($_.Exception.Message)); start the browser with $launcher" }
      }
      Say "    ($($info.Name) gets its own profile for the fleet, apart from your everyday one: sign in to your sites there once)"
    }
  }

  # ---- 6. cdp env in Linux: the port and the browser; cdp-toolkit finds the Windows host itself
  if ($NoBrowser) { Step "6/10 cdp env: skipped (-NoBrowser)" }
  else {
    Step "6/10 cdp env: CDP_PORT=$Port CDP_BROWSER_APP=$pick in Linux"
    $binVar = if ($pick) { $pick.ToUpper() + '_BIN' } else { '<BROWSER>_BIN' }
    $winExe = if ($found -and $found.Contains($pick)) { [string]$found[$pick] } else { '' }
    $rc6 = @"
set -e
b='# >>> fleet cdp browser (tmux-agent-fleet-kit windows) >>>'
e='# <<< fleet cdp browser (windows) <<<'
body="export CDP_PORT=$Port CDP_BROWSER_APP=$pick"
win='$($winExe -replace "'", "'\''")'
if [ -n "`$win" ] && command -v wslpath >/dev/null 2>&1 && bin=`$(wslpath -u "`$win" 2>/dev/null); then
  body="`$body
export $binVar='`$bin'"
fi
block="`$b
`$body
`$e"
# a login shell that is not interactive (how the app and wsl.exe start the fleet) stops early in Ubuntu's ~/.bashrc,
# so the block also goes in the file such a shell reads
login="`$HOME/.profile"
for f in .bash_login .bash_profile; do [ ! -e "`$HOME/`$f" ] || login="`$HOME/`$f"; done
files="`$HOME/.bashrc `$login"
case "`$(getent passwd "`$(id -un)" 2>/dev/null | cut -d: -f7)" in */zsh) files="`$files `$HOME/.zshenv" ;; esac
for f in `$files; do
  [ -L "`$f" ] && { echo "    warn: `$f is a symlink; add: `$body"; continue; }
  touch "`$f"
  cur=`$(sed -n '/^# >>> fleet cdp browser (tmux-agent-fleet-kit windows)/,/^# <<< fleet cdp browser (windows)/p' "`$f")
  if [ "`$cur" = "`$block" ]; then echo "    ok: CDP_PORT in `$f"; continue; fi
  if [ -n "`$cur" ]; then sed -i.bak '/^# >>> fleet cdp browser (tmux-agent-fleet-kit windows)/,/^# <<< fleet cdp browser (windows)/d' "`$f" && rm -f "`$f.bak"; fi
  printf '%s\n' "`$block" >> "`$f"
  echo "    ok: CDP_PORT and CDP_BROWSER_APP added to `$f"
done
"@
    if ($script:Dry -or -not $user -or -not $pick) { Plan "add 'export CDP_PORT=$Port CDP_BROWSER_APP=$(if ($pick) { $pick } else { '<browser>' })' and $binVar (a marked block) to ~/.bashrc and ~/.profile (and ~/.zshenv when the login shell is zsh) of $(if ($user) { $user } else { 'your Linux user' }) in $Distro" }
    elseif ((Invoke-WslBash -User $user -Script $rc6) -ne 0) { Fail "could not write CDP_PORT in Linux" }
  }

  # ---- 7. kit: bootstrap.sh inside Linux
  if ($NoKit) { Step "7/10 kit: skipped (-NoKit)" }
  else {
    Step "7/10 kit: bootstrap.sh inside $Distro"
    $ba = @('--no-desks') + $BootstrapArgs
    # never ask, unless -Ask: bootstrap.sh's own questions (your name, your GitHub user) too
    if (-not $Ask -and -not ($ba -contains '--yes' -or $ba -contains '-y')) { $ba += '--yes' }
    if ($script:Dry) { $ba += '--dry-run' }
    $q = ($ba | ForEach-Object { "'" + ($_ -replace "'", "'\''") + "'" }) -join ' '
    $ref = Get-Seam 'FLEET_KIT_REF' ''
    $envs = "export FLEET_BOOTSTRAP_WSL=1"
    if (-not $NoBrowser) { $envs += " CDP_PORT=$Port"; if ($pick) { $envs += " CDP_BROWSER_APP=$pick" } }
    if ($ref) { $envs += " FLEET_KIT_REF='" + ($ref -replace "'", "'\''") + "'" }
    $root = @"
$(Get-KeepLog 'root')
command -v curl >/dev/null 2>&1 || { apt-get update -q && apt-get install -y -q curl ca-certificates; } || exit 1
f=`$(mktemp) || exit 1
# a file, not a pipe: a failed download must stop here, not feed bash nothing and look done
curl -fsSL -o "`$f" '$script:Raw/install/linux-root.sh' || { echo "FAIL could not download $script:Raw/install/linux-root.sh"; rm -f "`$f"; exit 1; }
bash "`$f"; r=`$?; rm -f "`$f"; exit `$r
"@
    $kit = @"
$(Get-KeepLog 'kit')
$envs
command -v curl >/dev/null 2>&1 || { echo 'FAIL curl is missing in Linux (sudo apt-get install -y curl), then rerun'; exit 1; }
f=`$(mktemp) || exit 1
curl -fsSL -o "`$f" '$script:Raw/bootstrap.sh' || { echo "FAIL could not download $script:Raw/bootstrap.sh"; rm -f "`$f"; exit 1; }
bash "`$f" $q; r=`$?; rm -f "`$f"; exit `$r
"@
    if ($script:Dry -or -not $user) { Plan "run in $Distro as root: $script:Raw/install/linux-root.sh (the apt packages; downloaded, then run)" }
    else {
      Say "    running in $Distro as root: $script:Raw/install/linux-root.sh"
      $k0 = Invoke-WslBash -User 'root' -Script $root
      if ($k0 -ne 0) { Warn "install/linux-root.sh exited $k0 (above); bootstrap.sh says what is still missing"; Add-LinuxLog 'root' 'root' } else { Ok "Linux packages ready" }
    }
    if (-not $user -or ($script:Dry -and -not $have)) { Plan "run in $Distro as $(if ($user) { $user } else { 'your Linux user' }): $script:Raw/bootstrap.sh $($ba -join ' ')" }
    else {
      Say "    running in $Distro as ${user}: $script:Raw/bootstrap.sh $($ba -join ' ')"
      Say "    this is the long step: it can take 10 minutes or more"
      $k = Invoke-WslBash -User $user -Script $kit -Login
      if ($k -ne 0) { Add-LinuxLog $user 'kit' }
      if ($k -eq 3) { Fail "bootstrap.sh in $Distro says Linux packages are missing (above); run this again (it runs install/linux-root.sh as root first)" }
      elseif ($k -ne 0) { Fail "bootstrap.sh in $Distro exited $k (above)" } else { Ok "bootstrap.sh finished"; if (-not $script:Dry) { Register-SignInStart } }
    }
    if ($script:Dry) { Plan "register a start at sign-in for your Windows user (Task Scheduler, no window): fleet start --at-sign-in in $Distro" }
  }

  # ---- 8. Claude Code for PowerShell
  if ($NoClaude) { Step "8/10 claude: skipped (-NoClaude)" }
  else {
    Step "8/10 claude: Claude Code for PowerShell"
    $gitCmd = Get-Seam 'FLEET_WIN_GIT_CMD' 'git'
    $claudeCmd = Get-Seam 'FLEET_WIN_CLAUDE_CMD' 'claude'
    $git = Find-Git $gitCmd
    if ($git) { Ok "git: $git" }
    elseif ($script:Dry) { Plan "run: winget install --id Git.Git -e --source winget --scope user (Claude Code on Windows uses Git Bash)" }
    else {
      $wg = Get-Seam 'FLEET_WIN_WINGET' 'winget'
      # Git's installer restarts itself with admin rights whenever the person could give them, --scope user or not
      Say "    Windows now asks for permission to install Git: choose Yes"
      Say "    running: $wg install --id Git.Git -e --source winget --scope user"
      $wrc = Invoke-Console $wg @('install', '--id', 'Git.Git', '-e', '--source', 'winget', '--scope', 'user', '--accept-package-agreements', '--accept-source-agreements')
      if ($wrc -ne 0) { Warn "winget could not install Git for Windows; Claude Code works without it. To add it later, get it from https://git-scm.com/download/win" } else { Ok "Git for Windows installed" }
    }
    $claudeBin = Join-Path (Join-Path $script:HomeDir '.local') 'bin'  # where Anthropic's installer puts claude.exe
    $claudeExe = Join-Path $claudeBin 'claude.exe'
    if (Get-Command $claudeCmd -ErrorAction SilentlyContinue) { Ok "claude: $((Get-Command $claudeCmd).Source)" }
    elseif (Test-Path -LiteralPath $claudeExe) { Ok "claude: $claudeExe" }
    elseif ($script:Dry) { Plan "run: irm https://claude.ai/install.ps1 | iex (Anthropic's Claude Code installer)" }
    else {
      $ci = Get-Seam 'FLEET_WIN_CLAUDE_INSTALL' ''
      Say "    running: irm https://claude.ai/install.ps1 | iex"
      try {
        if ($ci) { $e = Invoke-Console $ci @(); if ($e -ne 0) { throw "exit $e" } }
        else {
          # in a PowerShell of its own: that installer ends with `exit` on a failure, which would close this window
          # It prints UTF-8, which an older console code page shows as garbage
          $enc = $null
          try { $enc = [Console]::OutputEncoding; [Console]::OutputEncoding = New-Object Text.UTF8Encoding($false) } catch { }
          try { $e = Invoke-Console 'powershell.exe' @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-Command', 'irm https://claude.ai/install.ps1 | iex') }
          finally { if ($enc) { try { [Console]::OutputEncoding = $enc } catch { } } }
          if ($e -ne 0) { throw "exit $e" }
        }
        Ok "Claude Code installed"
      } catch { Warn "the Claude Code installer failed ($($_.Exception.Message)); see https://docs.anthropic.com/en/docs/claude-code/setup" }
    }
    # that installer leaves its folder off the PATH, and says so; without it `claude` is not found in PowerShell
    if (-not $script:Dry -and (Test-Path -LiteralPath $claudeExe)) {
      try {
        if (Add-UserPath $claudeBin) { Ok "claude works in a new PowerShell window (its folder was added to your PATH)" } else { Ok "claude's folder is on your PATH" }
      } catch { Warn "could not add $claudeBin to your PATH ($($_.Exception.Message)); start claude with its full path: $claudeExe" }
    }
  }

  # ---- 9. the Fleet UI app
  $script:AppReady = $false
  $script:AppWhy = 'the app is not installed'
  if ($NoApp) { Step "9/10 app: skipped (-NoApp)"; $script:AppWhy = '-NoApp' }
  else {
    Step "9/10 app: Fleet UI for Windows"
    if ($script:Dry) { Plan "download and quietly install the Fleet UI app for this Windows user (newest ui-v* release, checked against its SHA256SUMS)" }
    else {
      try { Install-FleetApp }
      catch {
        # a refused, cancelled or removed installer throws: it must not take the checks and the rest with it
        Fail "Fleet UI was not installed: Windows would not run or read its installer ($(($_.Exception.Message -replace '\s+', ' ').Trim(' .'))). Everything else goes on; paste the same line again later, and if it fails again send the report."
        $script:AppWhy = 'the installer failed to start'
      }
    }
  }

  # ---- 10. checks
  if ($script:Dry) {
    Step "10/10 checks"
    if (-not $NoBrowser) { Plan "start $launcher, then run in ${Distro}: curl -fsS $cdp/json/version" }
    if (-not $NoKit) { Plan "check the tools, the page, the app and the fleet's hub, and write $script:ReportName on the Desktop" }
    Say ""
    Say "==> dry run: nothing changed"
    return 0
  }
  Step "10/10 checks: what works on this PC (a few minutes; Fleet UI and the browser may open and close by themselves)"
  $script:WindowsBefore = @(Get-OpenWindows)
  $state = Get-WslState
  $now = if ($state.Versions.ContainsKey($Distro)) { $state.Versions[$Distro] } else { 0 }
  if ($now -eq 2) { Check 'PASS' "$Distro runs on WSL 2" '' }
  elseif ($now -eq 1 -and $Wsl1) { Check 'SKIP' "$Distro runs on WSL 2" 'WSL 1 was asked for with -Wsl1' }
  else { Check 'FAIL' "$Distro runs on WSL 2" "it runs on WSL $now" }
  $hasFleet = $false
  if ($NoKit) { foreach ($n in @('The fleet and its tools are in Ubuntu', 'The fleet page is built')) { Check 'SKIP' $n '-NoKit' } }
  else { $hasFleet = Test-LinuxTools }
  Test-Hub $hasFleet
  if ($NoBrowser) { Check 'SKIP' 'Ubuntu reaches the browser' '-NoBrowser' }
  elseif (-not (Test-Path -LiteralPath $launcher)) { Check 'FAIL' 'Ubuntu reaches the browser' 'the browser launcher is missing' }
  else {
    $okp = $false
    $asks = @('-d', $Distro, '-u', $user, '-e', 'curl', '-fsS', '--max-time', '3', "$cdp/json/version")
    $c = Invoke-Wsl $asks
    $isUp = $c.Code -eq 0 -and $c.Out -match '"Browser"'  # started again, it would open a new tab over this window
    $start = Get-Seam 'FLEET_WIN_START' ''
    $refused = $false
    if ($isUp) { $okp = $true }
    else {
      try {
        if ($start) { Start-Process -FilePath $start -ArgumentList (ConvertTo-ArgLine @($launcher)) -Wait } else { Start-Process -FilePath $launcher -WindowStyle Hidden }
      } catch {
        $refused = $true
        $script:Log.Add("    the browser did not start: $(($_.Exception.Message -replace '\s+', ' ').Trim(' .'))")
      }
    }
    for ($i = 0; $i -lt 15 -and -not $okp -and -not $refused; $i++) {
      $c = Invoke-Wsl $asks
      if ($c.Code -eq 0 -and $c.Out -match '"Browser"') { $okp = $true } else { Start-Sleep -Seconds 2 }
    }
    # its window can come after its debug port answers, and Edge opens large whatever it is asked
    for ($i = 0; $i -lt 20 -and $okp -and -not $isUp -and -not (Hide-OwnWindows); $i++) { Start-Sleep -Milliseconds 500 }
    if ($okp) { Ok "Linux reaches the browser at $cdp"; Check 'PASS' 'Ubuntu reaches the browser' '' }
    elseif ($refused) {
      Check 'FAIL' 'Ubuntu reaches the browser' 'Windows did not let the browser start'
      Say "    open that browser from the Start menu once, then paste the same line again"
    }
    elseif ($ver -eq 2 -and -not $mirrorOk) { Check 'SKIP' 'Ubuntu reaches the browser' 'this Windows version cannot share it with Linux' }
    else {
      Check 'FAIL' 'Ubuntu reaches the browser' "no answer from $cdp"
      Say "    close every window of that browser, then run this again"
    }
  }

  if ($script:Bad) { return 1 }
  return 0
}

function Show-Intro {
  Say ""
  Say "This sets up the fleet on this PC: Linux inside Windows (WSL), the fleet itself, Claude Code and the Fleet UI app."
  if ($Ask) { Say "  - It asks a few questions (-Ask). Windows itself asks for permission twice, once for WSL and once for Git: choose Yes both times." }
  else { Say "  - It asks you nothing. Windows itself asks for permission twice, once for WSL and once for Git: choose Yes both times." }
  Say "  - It can take half an hour. Leave this window open and the PC awake."
  Say "  - Windows may need one restart. This tells you when; after you sign in again it carries on by itself."
  Say "  - If anything stops it, paste the same line again: what is already done is kept."
  Say "  - A browser window and the Fleet UI app open near the end. Leave them: this setup minimizes them when it is done."
  Say "  - At the end it checks what works and puts a report on your Desktop."
  Say ""
}

function Format-WslText([string]$out) {
  # wsl.exe's message without its progress lines, its "file an issue" line and repeats
  $seen = @()
  foreach ($l in ($out -split "`r?`n")) {
    $l = $l.Trim()
    if ($l -and $l -notmatch '^(Downloading|Installing): |github\.com/microsoft/WSL/issues' -and $seen -notcontains $l) { $seen += $l }
  }
  return ($seen -join "`n      ")
}

function Get-WslHint([string]$out) {
  if ($out -match '0x80370102|0x80370114|HCS_E_HYPERV_NOT_INSTALLED|HCS_E_SERVICE_NOT_AVAILABLE|[Vv]irtual [Mm]achine [Pp]latform|[Vv]irtuali[sz]ation') {
    return "This usually means virtualization is turned off on this PC. It is a switch in the PC's startup settings (BIOS/UEFI), called Intel VT-x, AMD-V or SVM. Turn it on, then paste the same line again."
  }
  return ''
}

function Get-KeepLog([string]$name) {
  # bash lines that also keep the script's output in ~/.fleet-setup-NAME.log, for the report. On exit it waits (bounded)
  # for tee to write the last lines, but never for a program the script left running. Not with -Ask: the questions
  # need a real terminal.
  if ($script:Dry) { return '' }  # a dry run writes nothing in Linux either
  if ($Ask) { return "rm -f `"`$HOME/.fleet-setup-$name.log`"" }
  return @"
keep="`$HOME/.fleet-setup-$name.log"; rm -f "`$keep"; (umask 077; : > "`$keep")
exec > >(exec tee "`$keep") 2>&1; keeper=`$!
trap 'r=`$?; exec >&- 2>&-; n=0; while [ `$n -lt 20 ] && kill -0 "`$keeper" 2>/dev/null; do sleep 0.1; n=`$((n + 1)); done; exit `$r' EXIT
"@
}

function Add-LinuxLog([string]$user, [string]$name) {
  # The end of a failed Linux step's output, and its error lines from further up, for the report.
  if ($Ask) { return }
  $r = Invoke-WslRead $user @"
# fleet-log $name
f="`$HOME/.fleet-setup-$name.log"; [ -f "`$f" ] || exit 0
grep -iE '^ *(FAIL|ERROR|E:|error:|fatal:)' "`$f" | tail -n 20
echo '...'
tail -n 60 "`$f"
"@
  if ($r.Out) { $script:LinuxLog += $r.Out + "`n" }
}

function Invoke-WslRead([string]$user, [string]$text) {
  # A short bash script in a login shell, like the app's own calls; returns its output instead of showing it.
  return (Invoke-Wsl (Get-WslBashArgs -User $user -Script $text -Login))
}

function Get-FwValues([string]$out) {
  # "FW key=value" lines; a login shell may print lines of its own around them
  $h = @{}
  foreach ($l in ($out -split "`r?`n")) { if ($l -match '^FW ([a-z.]+)=(.*)$') { $h[$Matches[1]] = $Matches[2].Trim() } }
  return $h
}

# ---------------------------------------------------------------- the app

function Get-AppKey {
  # the installer's own entry in "Installed apps" for this Windows user
  return (Get-ItemProperty -Path 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\Fleet UI' -ErrorAction SilentlyContinue)
}

function Get-AppVersion {
  # the installed app's version, or $null
  $f = Get-Seam 'FLEET_WIN_APP_VERSION' ''
  $v = ''
  if ($f) { if (Test-Path -LiteralPath $f) { $v = ([IO.File]::ReadAllText($f)).Trim() } }
  else { $k = Get-AppKey; if ($k -and $k.PSObject.Properties['DisplayVersion']) { $v = [string]$k.DisplayVersion } }
  if ($v -match '^(\d+\.\d+\.\d+)') { return [version]$Matches[1] }
  return $null
}

function Get-AppExe {
  $f = Get-Seam 'FLEET_WIN_APP_EXE' ''
  if ($f) { return $f }
  $k = Get-AppKey
  $dir = ''
  if ($k -and $k.PSObject.Properties['InstallLocation']) { $dir = ([string]$k.InstallLocation).Trim('"') }
  if (-not $dir) { $dir = Join-Path $script:LocalDir 'Fleet UI' }
  if (-not (Test-Path -LiteralPath $dir)) { return '' }
  $e = @(Get-ChildItem -LiteralPath $dir -Filter '*.exe' | Where-Object { $_.Name -notmatch 'uninst' })
  if ($e.Count) { return $e[0].FullName }
  return ''
}

function Get-HttpStatus($err) {
  try { return [int]$err.Exception.Response.StatusCode } catch { return 0 }
}

function Find-AppRelease {
  # The newest ui-v* release with a Windows installer and a SHA256SUMS file, over GitHub's public API with no sign-in.
  # By tag name, not by the release list: the kit's own releases push the app's off its first page.
  # @{ Version; Name; Url; SumUrl }, or @{ Why } when there is none to use.
  try { $refs = Invoke-RestMethod -UseBasicParsing -TimeoutSec 30 -Uri "$script:AppApi/git/matching-refs/tags/ui-v" }
  catch {
    if ((Get-HttpStatus $_) -eq 404) { $refs = @() }
    else { return @{ Why = "GitHub did not answer ($($_.Exception.Message))" } }
  }
  $vers = @()
  foreach ($r in @($refs | ForEach-Object { $_ })) {
    if ($r -and $r.PSObject.Properties['ref'] -and [string]$r.ref -match '^refs/tags/ui-v(\d+\.\d+\.\d+)$') { $vers += [version]$Matches[1] }
  }
  $vers = @($vers | Where-Object { $_ -ge $script:AppMin } | Sort-Object -Descending | Select-Object -First 5)
  foreach ($v in $vers) {
    try { $rel = Invoke-RestMethod -UseBasicParsing -TimeoutSec 30 -Uri "$script:AppApi/releases/tags/ui-v$v" }
    catch {
      if ((Get-HttpStatus $_) -eq 404) { continue }  # a tag whose release is still being built
      return @{ Why = "GitHub did not answer ($($_.Exception.Message))" }
    }
    $name = "fleet-ui-$v-windows-x64-setup.exe"
    $exe = @($rel.assets | Where-Object { $_.name -eq $name })
    $sum = @($rel.assets | Where-Object { $_.name -eq 'SHA256SUMS' })
    if ($exe.Count -and $sum.Count) {
      return @{ Version = $v; Name = $name; Url = [string]$exe[0].browser_download_url; SumUrl = [string]$sum[0].browser_download_url }
    }
  }
  return @{ Why = 'no Fleet UI for Windows is published yet' }
}

function Install-FleetApp {
  $have = Get-AppVersion
  $rel = Find-AppRelease
  if ($rel.ContainsKey('Why')) {
    if ($have -and $have -ge $script:AppMin) { Ok "Fleet UI $have is installed (no update looked up: $($rel.Why))"; $script:AppReady = $true; return }
    Warn "$($rel.Why), so the app is not installed. Everything else goes on; paste the same line again later to add it"
    $script:AppWhy = $rel.Why
    return
  }
  $v = $rel.Version
  if ($have -and $have -ge $v) { Ok "Fleet UI $have is installed"; $script:AppReady = $true; return }
  $dir = Join-Path $script:StateDir 'download'
  $file = Join-Path $dir $rel.Name
  New-Item -ItemType Directory -Force -Path $dir | Out-Null
  $keepProgress = $ProgressPreference
  try {
    $script:ProgressPreference = 'SilentlyContinue'  # its progress bar makes Windows PowerShell 5.1 downloads crawl
    Say "    downloading Fleet UI $v"
    try {
      Invoke-WebRequest -UseBasicParsing -TimeoutSec 600 -Uri $rel.Url -OutFile $file
      Invoke-WebRequest -UseBasicParsing -TimeoutSec 60 -Uri $rel.SumUrl -OutFile "$file.sums"
    } catch { Fail "Fleet UI did not download ($($_.Exception.Message))"; $script:AppWhy = 'the download failed'; return }
    $want = ''
    foreach ($l in ([IO.File]::ReadAllText("$file.sums") -split "`r?`n")) {
      if ($l -match '^([0-9A-Fa-f]{64})\s+\*?(\S+)$' -and $Matches[2] -eq $rel.Name) { $want = $Matches[1] }
    }
    $got = (Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash
    if (-not $want -or $want -ne $got) {
      Fail "The Fleet UI download does not match its published checksum, so it was deleted and not installed"
      $script:AppWhy = 'the download did not match its checksum'; return
    }
    Ok "the download matches its published checksum"
    $seam = Get-Seam 'FLEET_WIN_APP_SETUP' ''
    $run = $file; $line = '/S'
    if ($seam) { $run = $seam; $line = ConvertTo-ArgLine @($file, '/S') }
    $p = Start-Process -FilePath $run -ArgumentList $line -PassThru
    $null = $p.Handle
    if ($p.WaitForExit(300000)) { $rc = $p.ExitCode } else { try { $p.Kill() } catch { }; $rc = 'no answer in 5 minutes' }
    if ("$rc" -ne '0') { Fail "The Fleet UI installer stopped (exit $rc)"; $script:AppWhy = 'the installer failed'; return }
    $now = Get-AppVersion
    if (-not $now -or $now -lt $v) { Fail "The Fleet UI installer finished, but Windows does not list Fleet UI $v"; $script:AppWhy = 'the installer failed'; return }
    Ok "Fleet UI $now installed (Start menu: Fleet UI)"
    $script:AppReady = $true
  } finally {
    $script:ProgressPreference = $keepProgress
    Remove-Item -LiteralPath $dir -Recurse -Force -ErrorAction SilentlyContinue
  }
}

function Invoke-App([string]$what) {
  # start (waits for its window), close (as the window's X does) or running; returns $true or $false
  $seam = Get-Seam 'FLEET_WIN_APP_CTL' ''
  if ($seam) { return ((Invoke-Console $seam @($what)) -eq 0) }
  $exe = Get-AppExe
  if (-not $exe) { return $false }
  $name = [IO.Path]::GetFileNameWithoutExtension($exe)
  if ($what -eq 'running') { return (@(Get-Process -Name $name -ErrorAction SilentlyContinue).Count -gt 0) }
  if ($what -eq 'start') {
    $sp = @{ FilePath = $exe }
    # a test's stand-in gets an argument: pwsh off Windows raises for a missing program only then
    if (Get-Seam 'FLEET_WIN_APP_EXE' '') { $sp.ArgumentList = '/S' }
    try { Start-Process @sp }
    catch {
      Say "    Windows did not let Fleet UI start ($(($_.Exception.Message -replace '\s+', ' ').Trim(' .'))). Open it from the Start menu later; the rest of the checks go on."
      return $false
    }
    for ($i = 0; $i -lt 60; $i++) {
      if (@(Get-Process -Name $name -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowHandle -ne 0 }).Count) { return $true }
      Start-Sleep -Milliseconds 500
    }
    return $false
  }
  foreach ($p in @(Get-Process -Name $name -ErrorAction SilentlyContinue)) { $null = $p.CloseMainWindow() }
  for ($i = 0; $i -lt 20; $i++) {
    if (-not @(Get-Process -Name $name -ErrorAction SilentlyContinue).Count) { return $true }
    Start-Sleep -Milliseconds 500
  }
  return $false
}

function Set-UbuntuMetricsOff([string]$user) {
  # The first time Ubuntu opens it asks whether to send usage reports to Canonical, with yes filled in, and what the
  # person types next (fleet start) lands in that question. Ubuntu skips it once its `wsl_setup` consent has a value,
  # so write the one that shares nothing, and say so. An answer already given, here or in Windows, is kept.
  $seam = Get-Seam 'FLEET_WIN_METRICS' ''
  $said = $null
  if ($seam) { if (Test-Path -LiteralPath $seam) { $said = [IO.File]::ReadAllText($seam).Trim() } }
  else { try { $said = [string](Get-ItemProperty -Path 'HKCU:\Software\Canonical\Ubuntu' -Name 'UbuntuInsightsConsent' -ErrorAction Stop).UbuntuInsightsConsent } catch { } }
  if ($said -match '^[01]$') { return }
  $c = Invoke-WslRead 'root' @"
# fleet-ubuntu metrics
command -v ubuntu-insights >/dev/null 2>&1 || { echo 'FW metrics=none'; exit 0; }
if su '$user' -c 'ubuntu-insights consent wsl_setup' >/dev/null 2>&1; then echo 'FW metrics=kept'; exit 0; fi
su '$user' -c 'ubuntu-insights consent wsl_setup -s=false' >/dev/null 2>&1
if su '$user' -c 'ubuntu-insights consent wsl_setup' >/dev/null 2>&1; then echo 'FW metrics=off'; else echo 'FW metrics=ask'; fi
"@
  $r = Get-FwValues $c.Out
  if ($r['metrics'] -eq 'off') { Ok "Ubuntu's usage reports to Canonical: left off. To share them, type in Ubuntu: ubuntu-insights consent wsl_setup -s=true" }
  elseif ($r['metrics'] -eq 'ask') { $script:MetricsOpen = $true }
}

function Get-OpenWindows {
  # process ids of the browsers and the app that show a window
  $seam = Get-Seam 'FLEET_WIN_WINDOWS' ''
  if ($seam) { return @(& $seam 'list' | Where-Object { $_ } | ForEach-Object { [int]$_ }) }
  $names = @($script:Browsers.Values | ForEach-Object { [IO.Path]::GetFileNameWithoutExtension(($_.Paths[0] -split '\\')[-1]) })
  $exe = Get-AppExe
  if ($exe) { $names += [IO.Path]::GetFileNameWithoutExtension($exe) }
  return @(Get-Process -Name $names -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowHandle -ne 0 } | ForEach-Object { $_.Id })
}
function Hide-OwnWindows {
  # Minimizes what the checks opened, so this window and its last lines stay in view. Windows of a program that was
  # open before the checks are left alone. Returns how many there are.
  if ($null -eq $script:WindowsBefore) { return 0 }
  $seam = Get-Seam 'FLEET_WIN_WINDOWS' ''
  $own = @(Get-OpenWindows | Where-Object { $script:WindowsBefore -notcontains $_ })
  foreach ($id in $own) {
    if ($seam) { $null = Invoke-Console $seam @('min', [string]$id) }
    elseif ($script:Native) {
      try { $null = [FleetSetup.Native]::ShowWindowAsync((Get-Process -Id $id -ErrorAction Stop).MainWindowHandle, 6) } catch { }
    }
  }
  return $own.Count
}

# ---------------------------------------------------------------- the checks

function Test-LinuxTools {
  # Returns $true when `fleet` is there. Asks in a login shell, as the app does.
  $r = Invoke-WslRead $script:User @'
# fleet-probe tools
for t in fleet bun node uv git tmux claude; do
  if command -v "$t" >/dev/null 2>&1; then echo "FW tool.$t=1"; else echo "FW tool.$t=0"; fi
done
echo "FW ver.node=$(node --version 2>/dev/null | head -1)"
echo "FW ver.kit=$(fleet version 2>/dev/null | head -1)"
echo "FW ver.claude=$(claude --version 2>/dev/null | head -1)"
d=$(dirname "$(readlink -f "$(command -v fleet)" 2>/dev/null)" 2>/dev/null)
if [ -f "$d/../ui/dist/index.html" ]; then echo "FW page=1"; else echo "FW page=0"; fi
if [ -s "$HOME/.claude/.credentials.json" ]; then echo "FW signedin=1"; else echo "FW signedin=0"; fi
'@
  $v = Get-FwValues $r.Out
  $bad = @()
  foreach ($t in @('fleet', 'bun', 'node', 'uv', 'git', 'tmux', 'claude')) { if (-not $v.ContainsKey("tool.$t") -or $v["tool.$t"] -ne '1') { $bad += "$t is missing" } }
  if ($v.ContainsKey('ver.node') -and $v['ver.node'] -match '^v?((\d+)[\d.]*)') {
    $script:Facts['node'] = $Matches[1]
    if ([int]$Matches[2] -lt 22) { $bad += "node $($Matches[1]) is older than 22" }
  }
  if ($v.ContainsKey('ver.kit') -and $v['ver.kit']) { $script:Facts['Kit'] = $v['ver.kit'] }
  if ($v.ContainsKey('ver.claude') -and $v['ver.claude']) { $script:Facts['Claude Code in Ubuntu'] = $v['ver.claude'] }
  if ($v.ContainsKey('signedin')) { $script:Facts['Claude signed in, in Ubuntu'] = $(if ($v['signedin'] -eq '1') { 'yes' } else { 'not yet' }) }
  if ($v.Count -eq 0) { $bad = @("Ubuntu did not answer, exit $($r.Code)") }
  if ($bad.Count) { Check 'FAIL' 'The fleet and its tools are in Ubuntu' ($bad -join ', ') } else { Check 'PASS' 'The fleet and its tools are in Ubuntu' '' }
  if ($v.ContainsKey('page') -and $v['page'] -eq '1') { Check 'PASS' 'The fleet page is built' '' } else { Check 'FAIL' 'The fleet page is built' '' }
  return ($v.ContainsKey('tool.fleet') -and $v['tool.fleet'] -eq '1')
}

function Get-Hub {
  # $null, or @{ hub; port; id; listen } of the running hub. Its address holds a key, so it never leaves Linux: the id
  # is a checksum of it, enough to tell the same hub from a new one.
  $r = Invoke-WslRead $script:User @'
# fleet-probe hub
u=$(fleet ui url 2>/dev/null | tail -1) || exit 0
case $u in http://*) ;; *) exit 0 ;; esac
p=${u#http://}; p=${p%%/*}; p=${p##*:}
echo "FW hub=1"
echo "FW port=$p"
echo "FW id=$(printf '%s' "$u" | cksum | tr -d ' ')"
echo "FW listen=$(ss -ltnH "sport = :$p" 2>/dev/null | awk '{print $4}' | sort -u | tr '\n' ' ')"
'@
  $v = Get-FwValues $r.Out
  if ($v.ContainsKey('hub') -and $v.ContainsKey('port') -and $v['port'] -match '^\d+$') { return $v }
  return $null
}

function Wait-Hub([int]$seconds) {
  $w = [Diagnostics.Stopwatch]::StartNew()
  do {
    $h = Get-Hub
    if ($h) { return $h }
    Start-Sleep -Milliseconds 500
  } while ($w.Elapsed.TotalSeconds -lt $seconds)
  return $null
}

function Start-HeldHub {
  # No app: start the hub as the app would, held open by a hidden wsl of ours.
  $a = Get-WslBashArgs -User $script:User -Login -Script @'
# fleet-hub hold
echo $$ > "$HOME/.fleet-setup-hub.pid"
exec fleet ui serve
'@
  $sp = @{ FilePath = $script:Wsl; ArgumentList = (ConvertTo-ArgLine $a); PassThru = $true }
  if ($env:OS -eq 'Windows_NT') { $sp.WindowStyle = 'Hidden' }
  try { $null = Start-Process @sp } catch { Say "    could not start the fleet's page: $($_.Exception.Message)" }
}

function Stop-HeldHub {
  $null = Invoke-WslRead $script:User @'
# fleet-hub stop
f=$HOME/.fleet-setup-hub.pid; p=$(cat "$f" 2>/dev/null); rm -f "$f"
case $p in ''|*[!0-9]*) exit 0 ;; esac
if tr '\0' ' ' < "/proc/$p/cmdline" 2>/dev/null | grep -q 'ui serve\|fleet_ui'; then kill "$p"; fi
'@
}

function Test-Loopback([string]$a) { return ($a -match '^(127\.\d+\.\d+\.\d+|\[?::1\]?|\[?::ffff:127\.\d+\.\d+\.\d+\]?)$') }

function Test-HubPrivate($h) {
  # Only this PC can reach it: every listen address, in Linux and in Windows, is a loopback one.
  $all = @()
  foreach ($a in ([string]$h['listen'] -split '\s+')) { if ($a) { $all += ($a -replace ':\d+$', '') } }
  $seam = Get-Seam 'FLEET_WIN_LISTEN' ''
  if ($seam) { $all += @(& $seam | ForEach-Object { ([string]$_).Trim() } | Where-Object { $_ }) }
  else {
    try { $all += @(Get-NetTCPConnection -State Listen -LocalPort ([int]$h['port']) -ErrorAction Stop | ForEach-Object { [string]$_.LocalAddress }) } catch { }
  }
  $open = @($all | Where-Object { -not (Test-Loopback $_) })
  if ($open.Count) { Check 'FAIL' 'Only this PC can reach the fleet' "it listens on $(($open | Select-Object -Unique) -join ', ')" }
  elseif ($all.Count) { Check 'PASS' 'Only this PC can reach the fleet' '' }
  else { Check 'SKIP' 'Only this PC can reach the fleet' 'neither Windows nor Linux listed its address' }

  $curl = Get-Seam 'FLEET_WIN_CURL' 'curl.exe'
  $nul = if ($env:OS -eq 'Windows_NT') { 'NUL' } else { '/dev/null' }
  $code = ''
  try { $code = ((& $curl -s -o $nul -w '%{http_code}' --max-time 10 "http://127.0.0.1:$($h['port'])/api/v1/health") | Out-String).Trim() } catch { }
  if ($code -eq '403') { Check 'PASS' 'The fleet refuses a visitor without its key' '' }
  elseif ($code -match '^[1-9]') { Check 'FAIL' 'The fleet refuses a visitor without its key' "it answered $code, not 403" }
  else { Check 'FAIL' 'The fleet refuses a visitor without its key' 'Windows got no answer from it' }
}

function Test-Hub([bool]$hasFleet) {
  $names = @('Fleet UI opens the fleet', 'The fleet stays up after Fleet UI closes', 'Fleet UI comes back to the same fleet')
  $wait = [int](Get-Seam 'FLEET_WIN_HUB_WAIT' '90')
  if ($script:AppReady) { $av = Get-AppVersion; $script:Facts['Fleet UI'] = "$av"; Check 'PASS' 'Fleet UI is installed' "$av" }
  elseif ($script:AppWhy -match 'failed|checksum') { Check 'FAIL' 'Fleet UI is installed' $script:AppWhy }
  else { Check 'SKIP' 'Fleet UI is installed' $script:AppWhy }
  if (-not $hasFleet) {
    foreach ($n in ($names + @('Only this PC can reach the fleet', 'The fleet refuses a visitor without its key'))) { Check 'SKIP' $n 'the fleet is not set up in Ubuntu' }
    return
  }
  $hub = $null
  if (-not $script:AppReady) { foreach ($n in $names) { Check 'SKIP' $n $script:AppWhy } }
  else {
    $wasOpen = Invoke-App 'running'
    $cold = $script:NewDistro -and -not $wasOpen
    # a cold start, only in an Ubuntu this run made: a rerun never stops a fleet that is at work
    if ($cold) { Invoke-Wsl @('--terminate', $Distro) | Out-Null }
    $w = [Diagnostics.Stopwatch]::StartNew()
    $up = $wasOpen
    if (-not $wasOpen) { $up = Invoke-App 'start' }
    if ($up) { $hub = Wait-Hub $wait }
    if ($hub) { Check 'PASS' $names[0] "$([int]$w.Elapsed.TotalSeconds) seconds$(if ($cold) { ', from a cold start' })" }
    elseif (-not $up) { Check 'FAIL' $names[0] 'its window did not open' }
    else { Check 'FAIL' $names[0] "no answer from the fleet after $wait seconds" }
    if (-not $hub) { foreach ($n in $names[1..2]) { Check 'SKIP' $n 'Fleet UI did not reach the fleet' } }
    elseif ($wasOpen) { foreach ($n in $names[1..2]) { Check 'SKIP' $n 'Fleet UI was already open, so it was left alone' } }
    else {
      $secs = [int](Get-Seam 'FLEET_WIN_CLOSE_WAIT' '120')
      $closed = Invoke-App 'close'
      if (-not $closed) { foreach ($n in $names[1..2]) { Check 'SKIP' $n 'Fleet UI did not close' } }
      else {
        Say "    Fleet UI closed; waiting $secs seconds to see that the fleet stays up"
        Start-Sleep -Seconds $secs  # no wsl call in here: one would keep Linux awake and hide the fault
        $after = Get-Hub
        if ($after -and $after['id'] -eq $hub['id']) { Check 'PASS' $names[1] "$secs seconds" }
        else { Check 'FAIL' $names[1] "gone after $secs seconds" }
        $again = Invoke-App 'start'
        $back = if ($again) { Wait-Hub $wait } else { $null }
        if (-not $after) { Check 'SKIP' $names[2] 'the fleet had stopped' }
        elseif ($back -and $back['id'] -eq $hub['id']) { Check 'PASS' $names[2] '' }
        else { Check 'FAIL' $names[2] $(if ($back) { 'it started a second one' } else { 'no answer' }) }
        $hub = $back
      }
    }
  }
  $held = $false
  if (-not $hub) { $hub = Get-Hub }
  if (-not $hub) { $held = $true; Start-HeldHub; $hub = Wait-Hub $wait }
  if ($hub) { Test-HubPrivate $hub }
  else { foreach ($n in @('Only this PC can reach the fleet', 'The fleet refuses a visitor without its key')) { Check 'FAIL' $n 'the fleet did not start' } }
  if ($held) { Stop-HeldHub }
}

# ---------------------------------------------------------------- the report

function Hide-Word([string]$t, [string]$word, [string]$with) {
  if ($word.Length -lt 2) { return $t }
  return [regex]::Replace($t, '(?i)(?<![A-Za-z0-9])' + [regex]::Escape($word) + '(?![A-Za-z0-9])', $with)
}

function Hide-Private([string]$t) {
  # Everything that names a person, this PC, a network or a secret goes. When unsure it hides too much.
  $t = [regex]::Replace($t, '\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(\x07|\x1b\\)', '')
  $rules = @(
    @('(?i)\b([a-z][a-z0-9+.-]*://)[^/\s@]+@', '$1[hidden]@'),
    @('(?i)\bBearer\s+\S+', 'Bearer [hidden]'),
    @('(?i)\b(Authorization)\s*:\s*(?!Bearer).+', '$1: [hidden]'),
    @('(?i)([?&](?:t|key|code|sig|token|access_token)=)[^&\s"'']+', '$1[hidden]'),
    @('(?i)\b([a-z0-9_]*(?:password|passwd|secret|token|api[_-]?key))(["'']?\s*[=:]\s*)\S+', '$1$2[hidden]'),
    @('\b(?:gh[a-z]_|github_pat_|sk-|xox[a-z]-|glpat-|npm_|AKIA|ASIA|AIza)[A-Za-z0-9_-]{8,}', '[hidden]'),
    @('\beyJ[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*', '[hidden]'),
    @('(?i)\b[0-9a-f]{32,}\b', '[hidden]'),
    @('(?<![A-Za-z0-9_-])(?=[A-Za-z_-]*[0-9])[A-Za-z0-9_-]{40,}', '[hidden]'),
    @('[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+', '[email]'),
    @('\b(name|GitHub user): .+', '$1: [hidden]'),
    @('\(GitHub user [^\s;)]+', '(GitHub user [hidden]'),
    @('(?i)\b(Logged in to \S+ (?:as|account)) \S+', '$1 [hidden]')
  )
  foreach ($r in $rules) { $t = [regex]::Replace($t, $r[0], $r[1]) }
  foreach ($p in @(@($script:Wsl, 'wsl'), @($script:StateDir, '[app data]\fleet-bootstrap'), @($script:LocalDir, '[app data]'), @($script:HomeDir, '[home]'), @([string]$env:USERPROFILE, '[home]'), @([string]$env:OneDrive, '[home]'))) {
    if ($p[0] -and $p[0].Length -gt 3) {
      foreach ($form in @($p[0], ($p[0] -replace '\\', '/'))) { $t = [regex]::Replace($t, '(?i)' + [regex]::Escape($form), ($p[1] -replace '\$', '$$$$')) }
    }
  }
  # any other home folder, up to the next separator (a Windows user name may hold spaces)
  $t = [regex]::Replace($t, '(?i)([a-z]:[\\/]+Users[\\/]+|/mnt/[a-z]/(?:Users)/)[^\\/:*?"<>|\r\n]+', '[home]')
  $t = [regex]::Replace($t, '/(?:home|Users)/[^\s/:''"]+', '[home]')
  $t = [regex]::Replace($t, '(?i)OneDrive - [^\\/:*?"<>|\r\n]+', 'OneDrive')
  for ($i = 0; $i -lt $BootstrapArgs.Count; $i++) {
    if ($BootstrapArgs[$i] -and $BootstrapArgs[$i] -notmatch '^-') { $t = Hide-Word $t $BootstrapArgs[$i] '[hidden]' }
  }
  foreach ($n in @([string]$env:USERNAME, $script:User, $LinuxUser)) {
    if ($n -and @('root', 'fleet', 'user', 'ubuntu') -notcontains $n.ToLower()) { $t = Hide-Word $t $n '[user]' }
  }
  foreach ($n in @([string]$env:COMPUTERNAME, [string]$env:USERDOMAIN, [string]$env:USERDNSDOMAIN)) {
    if ($n -and @('workgroup', 'fleet', 'windows') -notcontains $n.ToLower()) { $t = Hide-Word $t $n '[this PC]' }
  }
  $t = [regex]::Replace($t, '(?i)\b(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}\b', '[mac]')
  $t = [regex]::Replace($t, '(?<![\d.])(?!127\.|0\.0\.0\.0(?!\d))(?:\d{1,3}\.){3}\d{1,3}(?![\d.]*\d)', '[ip]')
  $t = [regex]::Replace($t, '(?i)(?<![0-9a-z:])(?!::1(?![0-9a-f:]))(?=[0-9a-f:]*[0-9a-f])(?=[0-9a-f:]*::|(?:[0-9a-f]{1,4}:){7})[0-9a-f:]{4,}(?:%\w+)?', '[ip]')
  return [regex]::Replace($t, '[^\x09\x0a\x0d\x20-\x7e]', '?')  # last, so a name with an accent is still found above
}

function Save-Report([int]$rc) {
  # Returns the file's path, or '' when it could not be written.
  $restart = $rc -eq 3
  if (-not $restart) { try {
    $wv = Invoke-Wsl @('--version')
    if ($wv.Code -eq 0 -and $wv.Out -match '(\d+\.\d+\.\d+)') { $script:Facts['WSL'] = $Matches[1] }
  } catch { } }
  $script:Facts['PowerShell'] = "$($PSVersionTable.PSVersion.Major).$($PSVersionTable.PSVersion.Minor)"
  $l = New-Object 'Collections.Generic.List[string]'
  $l.Add('Fleet setup report')
  $l.Add((Get-Date).ToUniversalTime().ToString('yyyy-MM-dd HH:mm') + ' UTC')
  $result = if ($rc -eq 0) { 'finished, nothing failed' } else { 'something failed, see FAIL below' }
  if ($restart) {
    $then = if ($script:ResumeKept) { 'the setup carries on by itself' } else { 'paste the same line again' }
    $result = "Windows has to be restarted. After you sign in again, $then."
  }
  $l.Add("Result: $result")
  $l.Add('Names, home folders, addresses and tokens were taken out. Nothing was uploaded.')
  $l.Add(''); $l.Add('Versions')
  foreach ($k in $script:Facts.Keys) { $l.Add("  ${k}: $($script:Facts[$k])") }
  $l.Add(''); $l.Add('Checks')
  if ($restart) { $l.Add('  none yet: they run after the restart') }
  elseif ($script:Checks.Count) { foreach ($c in $script:Checks) { $l.Add("  $c") } } else { $l.Add('  none ran: the setup stopped before them') }
  if (-not $restart) { $l.Add(''); $l.Add('Not checked here (a person has to look)') }
  if (-not $restart) { foreach ($n in @('the app on a PC with no WSL, with a second Linux, and with its page deleted', 'Claude signed in, the desks started, and typing into one from the app',
      'the fleet still up 10 minutes after Fleet UI closes', 'the other WSL network mode', 'a call answered in the app, the Desks menu, a Windows notification')) { $l.Add("  - $n") } }
  if ($script:LinuxLog) { $l.Add(''); $l.Add('What Linux said at the end of the failed step'); foreach ($x in ($script:LinuxLog -split "`r?`n")) { $l.Add("  $x") } }
  $l.Add(''); $l.Add('Steps'); foreach ($x in $script:Log) { $l.Add("  $x") }
  $text = (Hide-Private ($l -join "`n")) -replace "`r?`n", "`r`n"
  $dirs = @((Get-Seam 'FLEET_WIN_DESKTOP' ([Environment]::GetFolderPath('Desktop'))), $script:HomeDir)  # GetFolderPath knows a Desktop moved into OneDrive
  foreach ($d in $dirs) {
    if (-not $d) { continue }
    $f = Join-Path $d $script:ReportName
    try { [IO.File]::WriteAllText($f, $text + "`r`n", (New-Object Text.UTF8Encoding($false))); return $f } catch { }
  }
  return ''
}

function Invoke-Main([hashtable]$bound) {
  try { $rc = [int](Invoke-FleetWindowsBootstrap $bound) }
  catch {
    Fail "Something went wrong that this setup did not expect: $($_.Exception.Message)"
    $script:Log.Add("    at line $($_.InvocationInfo.ScriptLineNumber)")
    $rc = 1
  }
  if ($script:Dry -or $rc -eq 2) { return $rc }
  if ($rc -eq 3) {
    # a person who waits sees a file that says what is going on; nothing more on screen, the restart line stays last
    try { $null = Save-Report $rc } catch { }
    return $rc
  }
  $file = ''
  try { $file = Save-Report $rc } catch { Say "    the report could not be made: $($_.Exception.Message)" }
  try { $null = Hide-OwnWindows } catch { }
  Say ""
  if ($rc -eq 0) {
    Say "==> done."
    Say "    One step is yours: open $Distro from the Start menu. The first time it needs a minute to get ready."
    if ($script:MetricsOpen) { Say "    It then asks about platform metrics: type y or n, as you like, and press Enter." }
    Say "    Then type this and press Enter:"
    Say ""
    Say "        fleet start"
    Say ""
    Say "    The first time, it opens Claude for you to sign in with your own account and to say yes to how the fleet"
    Say "    works. It tells you which keys to press. After that the fleet starts."
    if ($script:SignInStart) { Say "    From then on it starts by itself when you sign in to Windows." }
  } else {
    Say "==> done with failures: the lines marked FAIL above say what did not work."
    Say "    Try once more: paste the same line again. What is already done is kept."
  }
  if ($file) {
    Say "    The report is $file"
    Say "    It is the one file to send back to whoever is helping you. Nothing was uploaded."
  }
  return $rc
}

$bound = @{} + $PSBoundParameters
$rc = Invoke-Main $bound
if ($PSCommandPath) { exit $rc } else { $global:LASTEXITCODE = $rc }
