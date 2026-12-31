@echo off
call "%~dp0server_config.bat"
start "Billing server (close to stop)" /min cmd /c ""%~dp0run_server.bat" local"
timeout /t 6 /nobreak >nul
start "" "http://127.0.0.1:%PORT%/"
echo Billing is starting. Other computers on your Wi-Fi can open  http://YOUR-IP:%PORT%  (find it with ipconfig).
echo To stop it, double-click "Stop Billing.bat".
timeout /t 8 >nul
