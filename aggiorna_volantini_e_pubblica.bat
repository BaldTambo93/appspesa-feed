@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
if not exist output mkdir output
set "LOG=output\scheduled_flyers.log"
echo. >> "%LOG%"
echo [%date% %time%] Avvio aggiornamento volantini >> "%LOG%"
python main.py --flyers-only >> "%LOG%" 2>&1
if errorlevel 1 (
    echo [%date% %time%] ERRORE durante --flyers-only (codice %ERRORLEVEL%) >> "%LOG%"
    exit /b 1
)
python main.py --merge-only --publish >> "%LOG%" 2>&1
if errorlevel 1 (
    echo [%date% %time%] ERRORE durante merge/publish (codice %ERRORLEVEL%) >> "%LOG%"
    exit /b 1
)
python controlla_feed.py >> "%LOG%" 2>&1
echo [%date% %time%] Aggiornamento volantini completato >> "%LOG%"
exit /b 0
