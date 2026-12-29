@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
if not exist output mkdir output
set "LOG=output\scheduled_flyers.log"
echo. >> "%LOG%"
echo [%date% %time%] Avvio aggiornamento volantini >> "%LOG%"
python main.py --flyers-only >> "%LOG%" 2>&1
if errorlevel 1 goto :errfly
python main.py --merge-only --publish >> "%LOG%" 2>&1
if errorlevel 1 goto :errpub
python controlla_feed.py >> "%LOG%" 2>&1
echo [%date% %time%] Aggiornamento volantini completato >> "%LOG%"
exit /b 0

:errfly
echo [%date% %time%] ERRORE durante --flyers-only >> "%LOG%"
exit /b 1

:errpub
echo [%date% %time%] ERRORE durante merge/publish >> "%LOG%"
exit /b 1
