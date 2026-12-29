$ErrorActionPreference = "SilentlyContinue"
Unregister-ScheduledTask -TaskName "AppSpesa - Aggiorna volantini e pubblica" -Confirm:$false
Write-Host "Attivita pianificata rimossa (se presente)."
