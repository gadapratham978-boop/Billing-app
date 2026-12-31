@echo off
rem Runs the billing app (and the online tunnel when asked). Keeps it running: restarts it if it stops.
rem Usage: run_server.bat local   |   run_server.bat online
call "%~dp0server_config.bat"
set MODE=%1
if "%MODE%"=="" set MODE=local
pushd "%~dp0.."
if not exist manage.py (echo manage.py not found. Keep the "server" folder inside the garment folder. & pause & exit /b 1)
if not exist "server\logs" mkdir "server\logs"
if /i "%MODE%"=="online" (
  start "billing-tunnel" /min cmd /c "cloudflared tunnel run --url http://localhost:%PORT% %TUNNEL_NAME% >> server\logs\tunnel.log 2>&1"
)
:loop
echo [%date% %time%] starting app >> server\logs\server.log
python manage.py runserver 0.0.0.0:%PORT% --noreload >> server\logs\server.log 2>&1
echo [%date% %time%] app stopped, restarting in 5 seconds >> server\logs\server.log
timeout /t 5 /nobreak >nul
goto loop
