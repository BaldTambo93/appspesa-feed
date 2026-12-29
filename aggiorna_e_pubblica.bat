@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
title AppSpesa FeedBuilder - Pubblica listini

echo ================================================================
echo  AppSpesa FeedBuilder - Pubblicazione catalogo su GitHub
echo ================================================================
echo.
echo  [1] Pubblica subito il feed gia' pronto  (--merge-only --publish)
echo      Nessun browser, pochi secondi.
echo  [2] Aggiorna tutti i supermercati e pubblica (--mode full_catalog --publish)
echo      Puo' durare a lungo.
echo  [Q] Esci
echo.
choice /c 12Q /n /m "Scelta [1/2/Q]: "
if errorlevel 3 goto :esci
if errorlevel 2 goto :completo
if errorlevel 1 goto :rapido

:rapido
echo.
echo Avvio: python main.py --merge-only --publish
python main.py --merge-only --publish
set "ESITO=%ERRORLEVEL%"
goto :esito

:completo
echo.
echo Avvio: python main.py --mode full_catalog --publish
python main.py --mode full_catalog --publish
set "ESITO=%ERRORLEVEL%"
goto :esito

:esito
echo.
echo ================================================================
if "%ESITO%"=="0" (
    echo  [OK] Catalogo pubblicato su GitHub.
    echo       URL: https://raw.githubusercontent.com/BaldTambo93/appspesa-feed/feed-data/output/price_feed.json.gz
) else if "%ESITO%"=="3" (
    echo  [ERRORE] Feed generato ma PUBBLICAZIONE GitHub fallita o bloccata dalla validazione.
    echo          Controlla il messaggio sopra e il file output\run_log.txt.
) else (
    echo  [ERRORE] Attivita terminata con codice %ESITO%.
    echo          Controlla il messaggio sopra e il file output\run_log.txt.
)
echo ================================================================
echo.
pause
exit /b %ESITO%

:esci
endlocal
exit /b 0
