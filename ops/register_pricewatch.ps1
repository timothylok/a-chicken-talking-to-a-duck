# Registers the "VoiceOS Price Watch" scheduled task. Run from an ELEVATED
# PowerShell. 10:05 and 18:05 daily, as the logged-in user (ops/pricewatch.py,
# no LLM): ntfy when a watched price moves. Same principal/settings convention
# as a sibling register_*.ps1.

$ErrorActionPreference = "Stop"

if (-not ([Security.Principal.WindowsPrincipal] [Security.Principal.WindowsIdentity]::GetCurrent()
        ).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw "Run this from an elevated PowerShell (Run as administrator)."
}

$name = "VoiceOS Price Watch"
$pyw  = "D:\ai\voice-ecosystem\asr\.venv\Scripts\pythonw.exe"
$script = "D:\ai\voice-ecosystem\ops\pricewatch.py"

$action = New-ScheduledTaskAction -Execute $pyw -Argument $script -WorkingDirectory "D:\ai\voice-ecosystem"
$trigger = @((New-ScheduledTaskTrigger -Daily -At "10:05"), (New-ScheduledTaskTrigger -Daily -At "18:05"))
# -At writes a fixed UTC offset, which shifts the runs at each NZ DST change;
# offset-free means local wall-clock time (see ops/set_task_localtime.ps1).
$trigger[0].StartBoundary = (Get-Date -Hour 10 -Minute 5 -Second 0).ToString("yyyy-MM-ddTHH:mm:ss")
$trigger[1].StartBoundary = (Get-Date -Hour 18 -Minute 5 -Second 0).ToString("yyyy-MM-ddTHH:mm:ss")
$principal = New-ScheduledTaskPrincipal -UserId "timlo" -LogonType S4U -RunLevel Limited

$settings = New-ScheduledTaskSettingsSet
$settings.Hidden = $true
$settings.StartWhenAvailable = $true
$settings.ExecutionTimeLimit = "PT15M"
$settings.DisallowStartIfOnBatteries = $false
$settings.StopIfGoingOnBatteries = $false
try { $settings.MultipleInstances = "IgnoreNew" } catch {}

Unregister-ScheduledTask -TaskName $name -Confirm:$false -ErrorAction SilentlyContinue
Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger `
    -Principal $principal -Settings $settings | Out-Null

$t = Get-ScheduledTask -TaskName $name
$i = $t | Get-ScheduledTaskInfo
"{0}: logon={1} state={2} next={3}" -f $t.TaskName, $t.Principal.LogonType, $t.State, $i.NextRunTime
