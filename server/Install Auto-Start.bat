@echo off
setlocal
echo Make Billing start by itself every time you sign in to Windows.
echo   1 = this computer only      2 = online (with the Cloudflare tunnel)
set /p CH=Type 1 or 2 and press Enter: 
set MODE=local
if "%CH%"=="2" set MODE=online
schtasks /create /tn "BillingServer" /tr "wscript.exe \"%~dp0hidden.vbs\" %MODE%" /sc onlogon /f
if errorlevel 1 (echo Could not create the task. Try right-click, Run as administrator. & pause & exit /b 1)
rem keep the computer awake while plugged in (ignored if Windows refuses)
powercfg /change standby-timeout-ac 0 >nul 2>&1
powercfg /change hibernate-timeout-ac 0 >nul 2>&1
echo.
echo Done. Billing will start (hidden) when you sign in, in "%MODE%" mode.
echo For a computer that should work after a power cut with nobody there, turn on automatic sign-in
echo (Windows: run netplwiz) and set the BIOS to "power on after power loss".
echo Logs are in the server\logs folder. To remove auto-start, run "Remove Auto-Start.bat".
pause
