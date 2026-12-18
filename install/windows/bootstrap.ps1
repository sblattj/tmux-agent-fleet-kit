<#
bootstrap.ps1: set up tmux-agent-fleet-kit on a Windows PC (issue Q1265 starter, see README "New Windows PC").
The fleet itself runs in Linux under WSL; this script gets Windows ready for it and then runs the kit's own
bootstrap.sh inside WSL.

  irm https://raw.githubusercontent.com/sblattj/tmux-agent-fleet-kit/main/install/windows/bootstrap.ps1 | iex
  & ([scriptblock]::Create((irm https://raw.githubusercontent.com/sblattj/tmux-agent-fleet-kit/main/install/windows/bootstrap.ps1))) -DryRun
  powershell -ExecutionPolicy Bypass -File bootstrap.ps1 [-DryRun] [options]

Run it in a normal (not admin) PowerShell window. It asks for admin rights once, through the Windows prompt, only
when WSL itself has to be installed. Re-runnable: every step checks first and skips what is already done.

Steps:
  1. windows   Windows build and CPU; WSL 2 needs build 19041 or newer, the shared localhost needs 22621 (Windows 11)
  2. wsl       WSL is installed (wsl --install --no-distribution, elevated). When Windows needs a restart the script
               registers itself to run again at the next sign-in (HKCU RunOnce), asks you to restart, and stops
  3. distro    the Linux distribution (-Distro, default Ubuntu) is installed, and has a Linux user of your own as its
               default user (you pick the user name; Linux asks for the password)
  4. network   WSL 2: networkingMode=mirrored in %USERPROFILE%\.wslconfig, so Linux reaches the Windows browser on
               127.0.0.1. WSL 1 shares localhost already. An existing other networkingMode is kept, with a warning
  5. browser   the Chromium browser the fleet drives (asked; -Browser edge|chrome|brave|vivaldi): a launcher that
               starts it with its debug port on 127.0.0.1 (-Port, default 9222), plus a Start menu shortcut
  6. cdp env   CDP_PORT and CDP_BROWSER_APP in Linux (~/.bashrc, and ~/.zshenv when the login shell is zsh):
               the port and the browser picked here. How Linux reaches the Windows browser is cdp-toolkit's job
  7. kit       as root in Linux: install/linux-root.sh (the apt packages); then as your Linux user: bootstrap.sh
               (curl ... | bash -s -- --no-desks <-BootstrapArgs>), both from the kit's newest release tag
  8. claude    Claude Code for PowerShell (Anthropic's install.ps1), and Git for Windows (winget) when git is missing
  9. check     the browser is started and Linux asks it for /json/version through 127.0.0.1

Options:
  -DryRun          print every step, change nothing (only read-only checks run; bootstrap.sh runs with --dry-run)
  -Yes             never ask: take the options and the defaults (bootstrap.sh gets --yes)
  -Distro NAME     the WSL distribution (default Ubuntu)
  -LinuxUser NAME  your Linux user name (default: asked, suggested from your Windows user name)
  -Browser NAME    edge, chrome, brave or vivaldi (default: asked among the installed ones, else edge)
  -Port N          the browser debug port (default 9222)
  -Wsl1            use WSL 1 (for a PC or VM where WSL 2 cannot start)
  -NoBrowser       skip steps 5, 6 and 9
  -NoClaude        skip step 8
  -NoKit           skip step 7
  -BootstrapArgs   arguments handed to bootstrap.sh, e.g. -BootstrapArgs '--human','Sam','--github-user','sam'
                   (a list: from cmd.exe use powershell -Command "& .\bootstrap.ps1 -BootstrapArgs '--human','Sam'";
                   powershell -File would hand the list over as one string)
Exit: 0 done, 1 a step failed, 2 bad usage, 3 restart Windows (the script runs again after you sign in).
No personal data is kept here: everything it writes names only what you typed in.
#>
[CmdletBinding()]
param(
  [switch]$DryRun,
  [switch]$Yes,
  [string]$Distro = 'Ubuntu',
  [string]$LinuxUser = '',
  [string]$Browser = '',
  [int]$Port = 9222,
  [switch]$Wsl1,
  [switch]$NoBrowser,
  [switch]$NoClaude,
  [switch]$NoKit,
  [string[]]$BootstrapArgs = @()
)

# Test seams (the kit's tests run this under pwsh on Linux with a fake wsl). Unset on a real PC.
#   FLEET_WIN_WSL           the wsl command (default wsl.exe)
#   FLEET_WIN_BUILD         the Windows build number
#   FLEET_WIN_ELEVATE       a command run as `<cmd> <exe> <args...>` instead of the Windows admin prompt
#   FLEET_WIN_RUNONCE       a file the resume command is written to instead of HKCU RunOnce
#   FLEET_WIN_RESTART_PENDING a file whose presence means "Windows has a restart pending" instead of the CBS key
#   FLEET_WIN_HOME          instead of %USERPROFILE%; FLEET_WIN_LOCALAPPDATA instead of %LOCALAPPDATA%
#   FLEET_WIN_BROWSER_ROOTS ';'-separated dirs searched for browsers instead of Program Files and %LOCALAPPDATA%
#   FLEET_WIN_START         a command run as `<cmd> <launcher>` instead of starting the browser
#   FLEET_WIN_CLAUDE_INSTALL a command run instead of Anthropic's install.ps1; FLEET_WIN_WINGET instead of winget
#   FLEET_WIN_CLAUDE_CMD, FLEET_WIN_GIT_CMD the command names probed (default claude, git)
#   FLEET_WIN_STARTER_URL   where the resume copy is downloaded from when the script was piped in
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
$script:Browsers = [ordered]@{
  edge    = @{ Name = 'Microsoft Edge'; Paths = @('Microsoft\Edge\Application\msedge.exe') }
  chrome  = @{ Name = 'Google Chrome'; Paths = @('Google\Chrome\Application\chrome.exe') }
  brave   = @{ Name = 'Brave'; Paths = @('BraveSoftware\Brave-Browser\Application\brave.exe') }
  vivaldi = @{ Name = 'Vivaldi'; Paths = @('Vivaldi\Application\vivaldi.exe') }
}
# WSL prints UTF-16 unless told otherwise; this makes its list output plain text.
$env:WSL_UTF8 = '1'

function Step([string]$t) { Write-Host "==> $t" }
function Ok([string]$t) { Write-Host "    ok: $t" }
function Plan([string]$t) { Write-Host "    [dry-run] would $t" }
function Warn([string]$t) { Write-Host "    warn: $t" }
function Fail([string]$t) { Write-Host "FAIL $t"; $script:Bad = 1 }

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
  try { $p = Start-Process @sp } catch { Write-Host "    could not run ${exe}: $($_.Exception.Message)"; return 127 }
  $null = $p.Handle  # Windows PowerShell 5.1 forgets the exit code unless the handle is opened before the exit
  $p.WaitForExit()
  $c = $p.ExitCode
  if ($null -eq $c) { $c = 0 }
  return [int]$c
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

function Get-WindowsBuild {
  $b = Get-Seam 'FLEET_WIN_BUILD' ''
  if ($b) { return [int]$b }
  return [int][Environment]::OSVersion.Version.Build
}

function Test-Interactive { return (-not $Yes) -and [Environment]::UserInteractive -and -not [Console]::IsInputRedirected }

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
  Register-Resume $bound
  Write-Host ""
  Write-Host "==> restart Windows now. After you sign in again this script runs by itself and carries on."
  return 3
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
  $file = Get-Seam 'FLEET_WIN_RUNONCE' ''
  if ($file) { Set-Content -Path $file -Value $cmd; return }
  $key = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\RunOnce'
  New-Item -Force -Path $key -ErrorAction SilentlyContinue | Out-Null
  Set-ItemProperty -Path $key -Name 'FleetBootstrap' -Value $cmd
}

function Invoke-Elevated([string]$exe, [string[]]$exeArgs) {
  $seam = Get-Seam 'FLEET_WIN_ELEVATE' ''
  if ($seam) { return (Invoke-Console $seam (@($exe) + $exeArgs)) }
  # Already elevated (an administrator shell, or an admin's ssh session, which has no desktop for a prompt): run it here.
  $admin = $false
  try { $admin = (New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator) } catch { }
  if ($admin) { return (Invoke-Console $exe $exeArgs) }
  try { $p = Start-Process -FilePath $exe -ArgumentList $exeArgs -Verb RunAs -Wait -PassThru }
  catch { Write-Host "    the admin prompt was refused or could not open: $($_.Exception.Message)"; return 1 }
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
  if ($Port -lt 1 -or $Port -gt 65535) { Write-Host "ERROR: -Port must be 1..65535"; return 2 }
  if ($Distro -notmatch '^[A-Za-z0-9._-]+$') { Write-Host "ERROR: -Distro holds characters a distribution name cannot have"; return 2 }
  if ($Browser -and -not $script:Browsers.Contains($Browser.ToLower())) {
    Write-Host ("ERROR: -Browser must be one of " + ($script:Browsers.Keys -join ', ')); return 2
  }
  if ($LinuxUser -and $LinuxUser -notmatch '^[a-z_][a-z0-9_-]{0,31}$') {
    Write-Host "ERROR: -LinuxUser must be lower case letters, digits, _ or -, starting with a letter"; return 2
  }
  foreach ($a in $BootstrapArgs) { if ($a -match "[`r`n`0`"]") { Write-Host "ERROR: -BootstrapArgs holds a line break or a double quote"; return 2 } }
  if (-not $script:HomeDir -or -not $script:LocalDir) { Write-Host "ERROR: USERPROFILE or LOCALAPPDATA is not set"; return 1 }
  if ($script:Dry) { Write-Host "==> dry run: every step is printed, nothing is changed" }
  Resolve-KitRaw
  Write-Host "==> kit scripts from $script:Raw"
  $ver = if ($Wsl1) { 1 } else { 2 }

  # ---- 1. windows
  Step "1/9 windows"
  $build = Get-WindowsBuild
  $arch = [string]$env:PROCESSOR_ARCHITECTURE
  Ok "Windows build $build$(if ($arch) { ", $arch" })"
  if ($build -lt 19041) { Fail "WSL needs Windows 10 version 2004 (build 19041) or newer; update Windows first"; return 1 }
  $mirrorOk = $build -ge 22621
  if ($ver -eq 2 -and -not $mirrorOk) {
    Warn "WSL 2 on this build cannot share localhost with Windows (needs Windows 11 22H2, build 22621): Linux will not reach the browser's debug port. Update Windows, or rerun with -Wsl1"
  }

  # ---- 2. wsl
  Step "2/9 wsl"
  $state = Get-WslState
  $justInstalled = $false
  if ($state.Installed) { Ok "WSL is installed" }
  elseif ($script:Dry) {
    $x = if ($Wsl1) { ' --enable-wsl1' } else { '' }
    Plan "run (admin prompt): $script:Wsl --install --no-distribution$x"
    Plan "register this script to run again after the restart (HKCU RunOnce), then ask you to restart Windows"
  } else {
    $wa = @('--install', '--no-distribution'); if ($Wsl1) { $wa += '--enable-wsl1' }
    Write-Host "    running (admin prompt): $script:Wsl $($wa -join ' ')"
    $rc = Invoke-Elevated $script:Wsl $wa
    if ($rc -ne 0 -and $rc -ne 3010 -and $rc -ne 1641) { Fail "wsl --install failed (exit $rc); rerun this script, or run it in an admin PowerShell"; return 1 }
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
    if ($d.Code -eq 0) { Ok "new distributions use WSL $ver" }
    elseif ($justInstalled -or (Test-RestartPending)) { return (Request-Restart $bound) }
    else { Warn "wsl --set-default-version $ver failed: $($d.Out)" }
  }

  # ---- 3. distro
  Step "3/9 distro: $Distro"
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
    Write-Host "    running: $script:Wsl --install -d $Distro --no-launch --version $ver"
    $r = Invoke-Wsl @('--install', '-d', $Distro, '--no-launch', '--version', "$ver")
    $state = Get-WslState
    if (-not ($state.Distros -contains $Distro)) {
      $r2 = Invoke-Wsl @('-d', $Distro, '-u', 'root', '-e', 'true')
      $state = Get-WslState
    }
    if (-not ($state.Distros -contains $Distro)) {
      Fail "$Distro did not install: $($r.Out). Run '$script:Wsl -d $Distro' once to finish it, then rerun this script"; return 1
    }
    Ok "$Distro installed (WSL $($state.Versions[$Distro]))"
    $user = 'root'
  }
  if ($user -and $user -ne 'root') { Ok "Linux user: $user (the default user of $Distro)" }
  else {
    $want = if ($LinuxUser) { $LinuxUser } else { Read-Answer "Your Linux user name" (Get-LinuxUserSuggestion) }
    if ($want -notmatch '^[a-z_][a-z0-9_-]{0,31}$' -or $want -eq 'root') { Fail "'$want' is not a Linux user name (lower case letters, digits, _ or -)"; return 1 }
    if ($script:Dry) {
      Plan "create the Linux user $want in $Distro (useradd -m -G sudo, then Linux asks for its password) and make it the default user (/etc/wsl.conf)"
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
      Write-Host "    Linux asks for a password for $want (it is the one sudo asks for later):"
      if ((Invoke-Console $script:Wsl @('-d', $Distro, '-u', 'root', '-e', 'passwd', $want)) -ne 0) { Warn "no password set; set one later in Linux with: sudo passwd $want" }
      Invoke-Wsl @('--terminate', $Distro) | Out-Null
      Ok "Linux user: $want (default user of $Distro)"
    }
    $user = $want
  }

  # ---- 4. network
  Step "4/9 network: Linux reaches Windows on 127.0.0.1"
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
        Write-Host "    running: $script:Wsl --shutdown (so the new setting takes effect)"
        Invoke-Wsl @('--shutdown') | Out-Null
      }
    }
  }

  # ---- 5. browser
  $launcher = Join-Path $script:StateDir 'fleet-cdp-browser.cmd'
  $cdp = "http://127.0.0.1:$Port"
  $pick = ''
  if ($NoBrowser) { Step "5/9 browser: skipped (-NoBrowser)" }
  else {
    Step "5/9 browser: the one the fleet drives over its debug port"
    $found = Find-Browsers
    $pick = $Browser.ToLower()
    if (-not $pick) {
      $names = @($found.Keys)
      if ($names.Count -eq 0) { $pick = 'edge' }
      elseif ($names.Count -eq 1 -or -not (Test-Interactive)) { $pick = $names[0] }
      else {
        for ($i = 0; $i -lt $names.Count; $i++) { Write-Host ("      {0}) {1}" -f ($i + 1), $script:Browsers[$names[$i]].Name) }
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
      Write-Host "    ($($info.Name) gets its own profile for the fleet, apart from your everyday one: sign in to your sites there once)"
    }
  }

  # ---- 6. cdp env in Linux: the port and the browser; cdp-toolkit finds the Windows host itself
  if ($NoBrowser) { Step "6/9 cdp env: skipped (-NoBrowser)" }
  else {
    Step "6/9 cdp env: CDP_PORT=$Port CDP_BROWSER_APP=$pick in Linux"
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
files="`$HOME/.bashrc"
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
    if ($script:Dry -or -not $user -or -not $pick) { Plan "add 'export CDP_PORT=$Port CDP_BROWSER_APP=$(if ($pick) { $pick } else { '<browser>' })' and $binVar (a marked block) to ~/.bashrc (and ~/.zshenv when the login shell is zsh) of $(if ($user) { $user } else { 'your Linux user' }) in $Distro" }
    elseif ((Invoke-WslBash -User $user -Script $rc6) -ne 0) { Fail "could not write CDP_PORT in Linux" }
  }

  # ---- 7. kit: bootstrap.sh inside Linux
  if ($NoKit) { Step "7/9 kit: skipped (-NoKit)" }
  else {
    Step "7/9 kit: bootstrap.sh inside $Distro"
    $ba = @('--no-desks') + $BootstrapArgs
    # -Yes means never ask: bootstrap.sh's own questions (your name, your GitHub user) too
    if ($Yes -and -not ($ba -contains '--yes' -or $ba -contains '-y')) { $ba += '--yes' }
    if ($script:Dry) { $ba += '--dry-run' }
    $q = ($ba | ForEach-Object { "'" + ($_ -replace "'", "'\''") + "'" }) -join ' '
    $ref = Get-Seam 'FLEET_KIT_REF' ''
    $envs = "export FLEET_BOOTSTRAP_WSL=1"
    if (-not $NoBrowser) { $envs += " CDP_PORT=$Port"; if ($pick) { $envs += " CDP_BROWSER_APP=$pick" } }
    if ($ref) { $envs += " FLEET_KIT_REF='" + ($ref -replace "'", "'\''") + "'" }
    $root = @"
command -v curl >/dev/null 2>&1 || { apt-get update -q && apt-get install -y -q curl ca-certificates; } || exit 1
f=`$(mktemp) || exit 1
# a file, not a pipe: a failed download must stop here, not feed bash nothing and look done
curl -fsSL -o "`$f" '$script:Raw/install/linux-root.sh' || { echo "FAIL could not download $script:Raw/install/linux-root.sh"; rm -f "`$f"; exit 1; }
bash "`$f"; r=`$?; rm -f "`$f"; exit `$r
"@
    $kit = @"
$envs
command -v curl >/dev/null 2>&1 || { echo 'FAIL curl is missing in Linux (sudo apt-get install -y curl), then rerun'; exit 1; }
f=`$(mktemp) || exit 1
curl -fsSL -o "`$f" '$script:Raw/bootstrap.sh' || { echo "FAIL could not download $script:Raw/bootstrap.sh"; rm -f "`$f"; exit 1; }
bash "`$f" $q; r=`$?; rm -f "`$f"; exit `$r
"@
    if ($script:Dry -or -not $user) { Plan "run in $Distro as root: $script:Raw/install/linux-root.sh (the apt packages; downloaded, then run)" }
    else {
      Write-Host "    running in $Distro as root: $script:Raw/install/linux-root.sh"
      $k0 = Invoke-WslBash -User 'root' -Script $root
      if ($k0 -ne 0) { Warn "install/linux-root.sh exited $k0 (above); bootstrap.sh says what is still missing" } else { Ok "Linux packages ready" }
    }
    if (-not $user -or ($script:Dry -and -not $have)) { Plan "run in $Distro as $(if ($user) { $user } else { 'your Linux user' }): $script:Raw/bootstrap.sh $($ba -join ' ')" }
    else {
      Write-Host "    running in $Distro as ${user}: $script:Raw/bootstrap.sh $($ba -join ' ')"
      $k = Invoke-WslBash -User $user -Script $kit -Login
      if ($k -eq 3) { Fail "bootstrap.sh in $Distro says Linux packages are missing (above); rerun this script (it runs install/linux-root.sh as root first)" }
      elseif ($k -ne 0) { Fail "bootstrap.sh in $Distro exited $k (above); fix what it says, then rerun this script" } else { Ok "bootstrap.sh finished" }
    }
  }

  # ---- 8. Claude Code for PowerShell
  if ($NoClaude) { Step "8/9 claude: skipped (-NoClaude)" }
  else {
    Step "8/9 claude: Claude Code for PowerShell"
    $gitCmd = Get-Seam 'FLEET_WIN_GIT_CMD' 'git'
    $claudeCmd = Get-Seam 'FLEET_WIN_CLAUDE_CMD' 'claude'
    if (Get-Command $gitCmd -ErrorAction SilentlyContinue) { Ok "git: $((Get-Command $gitCmd).Source)" }
    elseif ($script:Dry) { Plan "run: winget install --id Git.Git -e --source winget (Claude Code on Windows uses Git Bash)" }
    else {
      $wg = Get-Seam 'FLEET_WIN_WINGET' 'winget'
      Write-Host "    running: $wg install --id Git.Git -e --source winget"
      if ((Invoke-Console $wg @('install', '--id', 'Git.Git', '-e', '--source', 'winget', '--accept-package-agreements', '--accept-source-agreements')) -ne 0) { Warn "winget could not install Git for Windows; get it from https://git-scm.com/download/win" } else { Ok "Git for Windows installed" }
    }
    if (Get-Command $claudeCmd -ErrorAction SilentlyContinue) { Ok "claude: $((Get-Command $claudeCmd).Source)" }
    elseif ($script:Dry) { Plan "run: irm https://claude.ai/install.ps1 | iex (Anthropic's Claude Code installer)" }
    else {
      $ci = Get-Seam 'FLEET_WIN_CLAUDE_INSTALL' ''
      Write-Host "    running: irm https://claude.ai/install.ps1 | iex"
      try {
        if ($ci) { $e = Invoke-Console $ci @(); if ($e -ne 0) { throw "exit $e" } }
        else { Invoke-RestMethod -UseBasicParsing https://claude.ai/install.ps1 | Invoke-Expression | Out-Host }
        Ok "Claude Code installed (open a new PowerShell window, then: claude)"
      } catch { Warn "the Claude Code installer failed ($($_.Exception.Message)); see https://docs.anthropic.com/en/docs/claude-code/setup" }
    }
  }

  # ---- 9. check: Linux reaches the browser
  if ($NoBrowser) { Step "9/9 check: skipped (-NoBrowser)" }
  else {
    Step "9/9 check: Linux asks the browser for $cdp/json/version"
    if ($script:Dry -or -not $user -or -not (Test-Path -LiteralPath $launcher)) { Plan "start $launcher, then run in ${Distro}: curl -fsS $cdp/json/version" }
    else {
      $start = Get-Seam 'FLEET_WIN_START' ''
      if ($start) { $null = Invoke-Console $start @($launcher) } else { Start-Process -FilePath $launcher -WindowStyle Hidden }
      $okp = $false
      for ($i = 0; $i -lt 15 -and -not $okp; $i++) {
        $c = Invoke-Wsl @('-d', $Distro, '-u', $user, '-e', 'curl', '-fsS', '--max-time', '3', "$cdp/json/version")
        if ($c.Code -eq 0 -and $c.Out -match '"Browser"') { $okp = $true } else { Start-Sleep -Seconds 2 }
      }
      if ($okp) { Ok "Linux reaches the browser at $cdp" }
      else { Warn "Linux got no answer from $cdp; close every window of the browser and start it from the launcher, then check in Linux: curl $cdp/json/version" }
    }
  }

  Write-Host ""
  if ($script:Dry) { Write-Host "==> dry run: nothing changed"; return 0 }
  if ($script:Bad) { Write-Host "==> done with failures (FAIL lines above); fix them and rerun this script"; return 1 }
  Write-Host "==> done. Next: open $Distro (Start menu, or: wsl -d $Distro), then run: fleet desks up"
  return 0
}

$bound = @{} + $PSBoundParameters
$rc = Invoke-FleetWindowsBootstrap $bound
if ($PSCommandPath) { exit $rc } else { $global:LASTEXITCODE = $rc }
