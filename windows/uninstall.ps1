<#
.SYNOPSIS
  Stops icecast-stats and removes its scheduled task and firewall rule.
  Keeps the data folder (history, log, geolocation files) and icecast-stats.env.
#>
param([string]$TaskName = "icecast-stats")
$ErrorActionPreference = "Stop"

$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw "Run this from an elevated PowerShell (Run as administrator)."
}

if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    Stop-ScheduledTask -TaskName $TaskName
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "Removed the '$TaskName' task."
}
Get-NetFirewallRule -Group "icecast-stats" -ErrorAction SilentlyContinue | Remove-NetFirewallRule
Get-NetFirewallRule -DisplayName "icecast-stats*" -ErrorAction SilentlyContinue | Remove-NetFirewallRule
Write-Host "Removed the firewall rule. Data and icecast-stats.env were kept; delete the folder to remove everything."
