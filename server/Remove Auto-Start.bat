@echo off
schtasks /delete /tn "BillingServer" /f
echo Auto-start removed.
pause
