@echo off
call "%~dp0server_config.bat"
start "Billing server (close to stop)" /min cmd /c ""%~dp0run_server.bat" online"
timeout /t 8 /nobreak >nul
start "" "http://127.0.0.1:%PORT%/"
echo Billing is starting, with the online tunnel "%TUNNEL_NAME%".
echo Open your domain address from any device. To stop it, double-click "Stop Billing.bat".
timeout /t 8 >nul
