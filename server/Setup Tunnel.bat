@echo off
rem One-time: connect your own domain to this computer through Cloudflare (needs: winget install --id Cloudflare.cloudflared)
call "%~dp0server_config.bat"
echo Your domain must already be added to your free Cloudflare account.
set /p HOST=Address you want, for example billing.yourdomain.com : 
cloudflared tunnel login
cloudflared tunnel create %TUNNEL_NAME%
cloudflared tunnel route dns %TUNNEL_NAME% %HOST%
echo.
echo Now add  "https://%HOST%"  to CSRF_TRUSTED_ORIGINS in config\settings.py, save it, then use "Start Billing (online).bat".
pause
