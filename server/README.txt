BILLING SERVER TOOLS  (keep this "server" folder inside the garment folder, next to manage.py)

Start Billing (this computer).bat   starts the app and opens it. Others on your Wi-Fi use http://YOUR-IP:8000
Start Billing (online).bat          starts the app and the Cloudflare tunnel (your domain address works from anywhere)
Stop Billing.bat                    stops both
Setup Tunnel.bat                    one-time: link your domain to this computer (needs cloudflared installed)
Install Auto-Start.bat              start by itself every time Windows is signed in to
Remove Auto-Start.bat               undo that
server_config.bat                   port and tunnel name

Moving to another computer: copy the whole garment folder, install Python + "pip install -r requirements.txt" and cloudflared,
run Setup Tunnel.bat (same tunnel name), then Install Auto-Start.bat. Run the server on ONE computer at a time.
Logs: server\logs\server.log and tunnel.log.
