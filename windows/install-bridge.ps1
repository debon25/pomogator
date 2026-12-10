param(
    [string] $Config = (Join-Path $env:LOCALAPPDATA 'Pomogator\settings.json')
)

$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$pythonWindowless = Join-Path $projectRoot '.venv\Scripts\pythonw.exe'
$pythonConsole = Join-Path $projectRoot '.venv\Scripts\python.exe'
$configPath = (Resolve-Path -LiteralPath $Config).Path
if (-not (Test-Path -LiteralPath $pythonWindowless -PathType Leaf)) {
    throw 'Create the project virtual environment and install requirements first.'
}

# Only install automatic startup after verifying this configuration end to end.
Push-Location -LiteralPath $projectRoot
try {
    & $pythonConsole -m pomogator bridge --once --config $configPath
    if ($LASTEXITCODE -ne 0) { throw 'Bridge verification failed. Automatic startup was not installed.' }
} finally {
    Pop-Location
}

$currentUser = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$action = New-ScheduledTaskAction -Execute $pythonWindowless `
    -Argument "-m pomogator bridge --config `"$configPath`"" -WorkingDirectory $projectRoot
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $currentUser
$principal = New-ScheduledTaskPrincipal -UserId $currentUser -LogonType Interactive
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([timespan]::Zero) `
    -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 2)
Register-ScheduledTask -TaskName 'Pomogator Obsidian bridge' -Action $action -Trigger $trigger `
    -Principal $principal -Settings $settings -Description 'Import private Telegram notes into Obsidian.' -Force
Start-ScheduledTask -TaskName 'Pomogator Obsidian bridge'
