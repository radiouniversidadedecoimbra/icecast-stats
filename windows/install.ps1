<#
.SYNOPSIS
  Installs (or updates) icecast-stats on Windows: no console window, starts at boot,
  restarts on its own if it stops, and opens the page only to the local network.

.DESCRIPTION
  Run from an elevated PowerShell in the folder you cloned/unzipped, e.g.
      powershell -ExecutionPolicy Bypass -File .\windows\install.ps1
  First run: creates icecast-stats.env from the example, locks it to SYSTEM + Administrators
  and stops so you can fill it in. Run it again afterwards. Re-running is safe (it updates).

  It never prints the password and never puts it anywhere but icecast-stats.env.

.PARAMETER Python
  Path to python.exe (3.8+). Default: the newest one found via the py launcher or PATH.
.PARAMETER AllowFrom
  Who may open the page, as a firewall RemoteAddress (e.g. 10.0.0.0/24). Default: the
  subnet of the BIND address.
.PARAMETER WithGeoIP
  Also pip-install geoip2 and download this month's free DB-IP Lite city + network files
  into the data folder (re-run monthly, or whenever, to refresh them).
#>
[CmdletBinding()]
param(
    [string]$Python,
    [string]$AllowFrom,
    [switch]$WithGeoIP,
    [string]$TaskName = "icecast-stats"
)
$ErrorActionPreference = "Stop"

$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw "Run this from an elevated PowerShell (Run as administrator)."
}

$Root = Split-Path $PSScriptRoot -Parent
$App = Join-Path $Root "app"
$EnvFile = Join-Path $Root "icecast-stats.env"
$Example = Join-Path $Root "icecast-stats.env.example"
$Data = Join-Path $Root "data"
if (-not (Test-Path (Join-Path $App "icecast_stats.py"))) { throw "app\icecast_stats.py not found next to windows\ - run this from the project folder." }

function Write-Step($msg) { Write-Host "==> $msg" -ForegroundColor Cyan }

# --------------------------------------------------------------- settings file
function Protect-EnvFile {
    # SYSTEM (S-1-5-18) and Administrators (S-1-5-32-544) only; SIDs work on any Windows language.
    & icacls.exe $EnvFile /inheritance:r /grant:r "*S-1-5-18:(F)" "*S-1-5-32-544:(F)" | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "Could not set permissions on $EnvFile" }
}

if (-not (Test-Path $EnvFile)) {
    Copy-Item $Example $EnvFile
    Protect-EnvFile
    Write-Host ""
    Write-Host "Created $EnvFile (readable by SYSTEM and Administrators only)." -ForegroundColor Yellow
    Write-Host "Fill in ICECAST_URL, ICECAST_USER, ICECAST_PASS, BIND and PORT, e.g. with:"
    Write-Host "    notepad `"$EnvFile`""
    Write-Host "then run this installer again."
    exit 1
}
Protect-EnvFile

# Read settings without ever printing them (the file holds the admin password).
$cfg = @{}
foreach ($line in Get-Content -LiteralPath $EnvFile -Encoding UTF8) {
    $l = $line.Trim()
    if ($l -and -not $l.StartsWith("#") -and $l.Contains("=")) {
        $k, $v = $l.Split("=", 2)
        $cfg[$k.Trim()] = $v.Trim()
    }
}
foreach ($k in "ICECAST_URL", "ICECAST_USER", "ICECAST_PASS") {
    if (-not $cfg[$k]) { throw "$k is empty in icecast-stats.env - fill it in and run again." }
}
if ($cfg["ICECAST_URL"] -match "example\.org") { throw "ICECAST_URL is still the example value in icecast-stats.env." }
$Bind = if ($cfg["BIND"]) { $cfg["BIND"] } else { "127.0.0.1" }
$Port = if ($cfg["PORT"]) { [int]$cfg["PORT"] } else { 8080 }
if ($cfg["DATA_DIR"]) { $Data = $cfg["DATA_DIR"] }

# --------------------------------------------------------------- bind address safety
function Test-PrivateIPv4([string]$ip) {
    $b = ([Net.IPAddress]::Parse($ip)).GetAddressBytes()
    return ($b[0] -eq 10) -or ($b[0] -eq 127) -or ($b[0] -eq 192 -and $b[1] -eq 168) -or
           ($b[0] -eq 172 -and $b[1] -ge 16 -and $b[1] -le 31) -or
           ($b[0] -eq 100 -and $b[1] -ge 64 -and $b[1] -le 127)   # 100.64/10: Tailscale/CGNAT
}
$parsed = $null
if (-not [Net.IPAddress]::TryParse($Bind, [ref]$parsed) -or $parsed.AddressFamily -ne "InterNetwork") {
    throw "BIND must be one IPv4 address of this machine (got '$Bind')."
}
if ($Bind -eq "0.0.0.0") {
    throw "BIND=0.0.0.0 would open the page on every network, including the internet. Use this machine's LAN IP."
}
if (-not (Test-PrivateIPv4 $Bind)) {
    throw "BIND=$Bind is a public address: the page shows listener IPs and has no password. Use a LAN or Tailscale IP."
}
$nic = $null
if ($Bind -ne "127.0.0.1") {
    $nic = Get-NetIPAddress -AddressFamily IPv4 -IPAddress $Bind -ErrorAction SilentlyContinue
    if (-not $nic) { throw "BIND=$Bind is not an address of this machine. Its addresses: $((Get-NetIPAddress -AddressFamily IPv4).IPAddress -join ', ')" }
}

# --------------------------------------------------------------- python
function Test-Python([string]$exe) {
    if (-not $exe -or -not (Test-Path $exe)) { return $false }
    if ($exe -like "*\WindowsApps\*") { return $false }   # Store alias: not usable by SYSTEM
    & $exe -c "import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)" 2>$null
    return ($LASTEXITCODE -eq 0)
}
if (-not $Python) {
    $candidates = @()
    if (Get-Command py.exe -ErrorAction SilentlyContinue) {
        $candidates += (& py.exe -3 -c "import sys; print(sys.executable)" 2>$null)
    }
    $candidates += (Get-Command python.exe -All -ErrorAction SilentlyContinue).Source
    $candidates += Get-ChildItem "$env:ProgramFiles\Python3*\python.exe", "$env:LOCALAPPDATA\Programs\Python\Python3*\python.exe" -ErrorAction SilentlyContinue | Sort-Object FullName -Descending | ForEach-Object FullName
    $Python = $candidates | Where-Object { Test-Python $_ } | Select-Object -First 1
}
if (-not (Test-Python $Python)) { throw "No usable Python 3.8+ found. Install it from python.org (not the Microsoft Store), or pass -Python C:\path\to\python.exe" }
$Pythonw = Join-Path (Split-Path $Python) "pythonw.exe"
if (-not (Test-Path $Pythonw)) { throw "pythonw.exe not found next to $Python" }
Write-Step "Python: $Python"

# --------------------------------------------------------------- data folder + optional geolocation
New-Item -ItemType Directory -Force $Data | Out-Null
if ($WithGeoIP) {
    Write-Step "Installing geoip2"
    & $Python -m pip install --quiet --upgrade geoip2
    if ($LASTEXITCODE -ne 0) { throw "pip install geoip2 failed" }
    $month = Get-Date -Format "yyyy-MM"
    foreach ($kind in "city", "asn") {
        $gz = Join-Path $Data "dbip-$kind-lite.mmdb.gz"
        $out = Join-Path $Data "dbip-$kind-lite.mmdb"
        Write-Step "Downloading DB-IP Lite $kind ($month)"
        Invoke-WebRequest -UseBasicParsing "https://download.db-ip.com/free/dbip-$kind-lite-$month.mmdb.gz" -OutFile $gz
        $in = [IO.File]::OpenRead($gz)
        $tmp = "$out.tmp"
        $outStream = [IO.File]::Create($tmp)
        try { (New-Object IO.Compression.GZipStream($in, [IO.Compression.CompressionMode]::Decompress)).CopyTo($outStream) }
        finally { $outStream.Close(); $in.Close() }
        Move-Item -Force $tmp $out
        Remove-Item $gz
    }
} else {
    & $Python -c "import geoip2" 2>$null
    if ($LASTEXITCODE -ne 0) { Write-Host "    (geoip2 not installed: no countries/networks. Re-run with -WithGeoIP to add them.)" }
}

# --------------------------------------------------------------- stop old instance, check the port
$old = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($old) {
    Write-Step "Stopping the existing '$TaskName' task"
    Stop-ScheduledTask -TaskName $TaskName
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Start-Sleep -Seconds 2
}
$busy = Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue |
    Where-Object { $_.LocalAddress -in @($Bind, "0.0.0.0", "::") }
if ($busy) {
    $p = Get-Process -Id $busy[0].OwningProcess -ErrorAction SilentlyContinue
    throw "Port $Port on $Bind is already in use by $($p.ProcessName) (pid $($busy[0].OwningProcess)). Pick another PORT in icecast-stats.env."
}

# --------------------------------------------------------------- firewall: local network only
Get-NetFirewallRule -Group "icecast-stats" -ErrorAction SilentlyContinue | Remove-NetFirewallRule
Get-NetFirewallRule -DisplayName "icecast-stats*" -ErrorAction SilentlyContinue | Remove-NetFirewallRule
if ($nic) {
    if (-not $AllowFrom) {
        $bytes = ([Net.IPAddress]::Parse($Bind)).GetAddressBytes()
        [Array]::Reverse($bytes)
        $ipNum = [BitConverter]::ToUInt32($bytes, 0)
        # (4294967295 = 0xFFFFFFFF; the hex literal would be read as -1 in Windows PowerShell)
        $mask = [uint32](([uint64]4294967295 -shl (32 - $nic.PrefixLength)) -band [uint64]4294967295)
        $netBytes = [BitConverter]::GetBytes([uint32]($ipNum -band $mask))
        [Array]::Reverse($netBytes)
        $AllowFrom = "$(([Net.IPAddress]$netBytes).IPAddressToString)/$($nic.PrefixLength)"
    }
    Write-Step "Firewall: TCP $Port on $Bind, allowed from $AllowFrom only"
    New-NetFirewallRule -DisplayName "icecast-stats (page from $AllowFrom)" -Group "icecast-stats" `
        -Direction Inbound -Action Allow -Protocol TCP -LocalPort $Port -LocalAddress $Bind `
        -RemoteAddress $AllowFrom -Profile Any | Out-Null
}

# --------------------------------------------------------------- scheduled task: boot, no window, restarts
Write-Step "Creating the '$TaskName' task (starts at boot, runs as SYSTEM, no window)"
$action = New-ScheduledTaskAction -Execute $Pythonw -Argument "`"$(Join-Path $App 'run.py')`"" -WorkingDirectory $Root
$trigger = New-ScheduledTaskTrigger -AtStartup
$runAs = New-ScheduledTaskPrincipal -UserId "S-1-5-18" -LogonType ServiceAccount -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
    -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Principal $runAs -Settings $settings `
    -Description "Icecast listener stats: logger + web page on http://${Bind}:${Port}/ (project: $Root)" | Out-Null
Start-ScheduledTask -TaskName $TaskName

# --------------------------------------------------------------- check it answers
Write-Step "Waiting for http://${Bind}:${Port}/ to answer"
$ok = $false
for ($i = 0; $i -lt 30 -and -not $ok; $i++) {
    Start-Sleep -Seconds 1
    try {
        $s = Invoke-RestMethod "http://${Bind}:${Port}/api/stats?hours=1" -TimeoutSec 5
        $ok = $true
    } catch { }
}
$log = Join-Path $Data "icecast-stats.log"
if ($ok) {
    Write-Host ""
    Write-Host "Running: http://${Bind}:${Port}/" -ForegroundColor Green
    Write-Host "Log:     $log"
    Write-Host "It starts by itself at every boot. To stop it for good: .\windows\uninstall.ps1"
} else {
    Write-Host "The page did not answer within 30 s. Last lines of $($log):" -ForegroundColor Red
    if (Test-Path $log) { Get-Content $log -Tail 15 }
    exit 1
}
