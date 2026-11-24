param(
    [ValidateRange(0, 23)][int]$HourIST = 20,
    [ValidateRange(0, 59)][int]$MinuteIST = 30,
    [string]$TaskName = 'AgriValue-Karnataka-Prices'
)
$ErrorActionPreference = 'Stop'
$backendRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$python = Join-Path $backendRoot '.venv\Scripts\pythonw.exe'
if (-not (Test-Path -LiteralPath $python)) { throw 'Create Backend/.venv and install requirements first.' }
if ([TimeZoneInfo]::Local.BaseUtcOffset -ne [TimeSpan]::FromMinutes(330)) {
    throw 'This task template requires machine time UTC+05:30. Use the built-in --schedule worker on other timezones.'
}
if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    throw "Task '$TaskName' already exists. Inspect it in Task Scheduler before changing it."
}
# Credentials never appear in arguments or task XML. pythonw runs without a console;
# all collection/import results are retained in database log tables.
$action = New-ScheduledTaskAction -Execute $python -Argument '-m app.collect_market_prices --once' -WorkingDirectory $backendRoot
$at = (Get-Date).Date.AddHours($HourIST).AddMinutes($MinuteIST)
$trigger = New-ScheduledTaskTrigger -Daily -At $at
$options = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 1)
$principal = New-ScheduledTaskPrincipal -UserId ([Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $options -Principal $principal
