# Registra (o aggiorna) l'attivita pianificata Windows per aggiornare e pubblicare i volantini.
# Eseguire in PowerShell:  powershell -ExecutionPolicy Bypass -File .\installa_schedulazione_volantini.ps1
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$script = Join-Path $root "aggiorna_volantini_e_pubblica.bat"
if (-not (Test-Path $script)) { throw "Script non trovato: $script" }
$action = New-ScheduledTaskAction -Execute "cmd.exe" -Argument ('/c "' + $script + '"') -WorkingDirectory $root
$triggers = @(
    (New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday -At 9am),
    (New-ScheduledTaskTrigger -Weekly -DaysOfWeek Thursday -At 9am)
)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 2)
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName "AppSpesa - Aggiorna volantini e pubblica" -Action $action -Trigger $triggers -Settings $settings -Principal $principal -Description "Aggiorna i volantini digitali di AppSpesa e pubblica il feed sul branch feed-data" -Force | Out-Null
Write-Host "[OK] Attivita pianificata registrata: lunedi e giovedi alle 09:00 (solo quando l'utente e' connesso)."
Write-Host "Log: $root\output\scheduled_flyers.log"
