# Register (or re-register) the weekly Meta token refresh as a Windows scheduled task.
# Run once from the main checkout:  powershell -File scripts/register_token_refresh_task.ps1
# Runs Mondays 09:00 as the current user; a missed run (PC off) runs at next start.
# Output goes to output/token_refresh.log. Failures raise a GitHub issue via gh.
$repo = Split-Path -Parent $PSScriptRoot
$python = (Get-Command python).Source
$log = Join-Path $repo 'output\token_refresh.log'
New-Item -ItemType Directory -Force (Join-Path $repo 'output') | Out-Null

$action = New-ScheduledTaskAction -Execute 'cmd.exe' -WorkingDirectory $repo `
    -Argument "/c `"`"$python`" refresh_token.py >> `"$log`" 2>&1`""
$trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday -At 9am
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -RunOnlyIfNetworkAvailable

Register-ScheduledTask -TaskName 'WWTS Meta token refresh' -Action $action `
    -Trigger $trigger -Settings $settings -Force `
    -Description 'python refresh_token.py in wwts-instagram-content-creation (ticket #43)'
