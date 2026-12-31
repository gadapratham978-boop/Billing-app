# Putting the billing software on a real server

This guide takes you from nothing to a live site such as `https://billing.yourcompany.com` that staff can open on a phone or PC. Follow it in order. Every command is meant to be copied as it is, except the words in CAPITALS, which you replace.

## 0. What you need

- A **domain name** (for example `yourcompany.com`) where you can add a DNS record.
- A **cloud server (VPS)** running **Ubuntu 24.04 LTS** with at least 2 GB of memory, in an Indian region (Mumbai or Hyderabad give the best speed). Any provider works: AWS, DigitalOcean, or an Indian host.
- On your Windows PC: the `garment` project folder with the new files extracted into it (the zip you downloaded adds `deploy/`, `requirements.txt` and `config/settings_production.py`).

## 1. Create the server and point the domain

1. Create the Ubuntu 24.04 server. Note its **IP address** and set up an SSH key or password for login.
2. In your domain's DNS settings add an **A record**: `billing` -> your server's IP address.
3. Log in from PowerShell: `ssh root@SERVER_IP` (or the user your provider gave you; commands below use `sudo`).

## 2. Basic safety

```bash
sudo apt update && sudo apt -y upgrade
sudo apt -y install ufw unattended-upgrades
sudo ufw allow OpenSSH
sudo ufw allow "Nginx Full"
sudo ufw --force enable
```

If you log in by SSH key, also turn off password logins later (`PasswordAuthentication no` in `/etc/ssh/sshd_config`).

## 3. Install the software the app needs

```bash
sudo apt -y install python3-venv python3-pip postgresql nginx certbot python3-certbot-nginx unzip
```

## 4. Create the app user and folders

```bash
sudo adduser --system --group --home /srv/garment garment
sudo mkdir -p /srv/garment/app /var/lib/garment/media /etc/garment /var/backups/garment
sudo chown -R garment:garment /srv/garment /var/lib/garment
```

## 5. Create the database

First make two random secrets (run this twice and keep both):

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(40))"
```

One is the **database password**, the other is the app's **secret key**. Then:

```bash
sudo -u postgres psql <<'SQL'
CREATE USER garment WITH PASSWORD 'THE_DATABASE_PASSWORD';
CREATE DATABASE garment OWNER garment;
SQL
```

## 6. Upload the project

On your **Windows PC**, in PowerShell:

```powershell
cd "C:\Users\Lenovo\Downloads\billing system"
tar -a -c -f garment.zip --exclude=venv --exclude=db.sqlite3 --exclude=__pycache__ --exclude=media garment
scp garment.zip YOURUSER@SERVER_IP:/tmp/
```

On the **server**:

```bash
sudo unzip -o /tmp/garment.zip -d /tmp/garment_upload
sudo cp -a /tmp/garment_upload/garment/. /srv/garment/app/
sudo chown -R garment:garment /srv/garment
```

## 7. Install the Python packages

```bash
sudo -u garment python3 -m venv /srv/garment/venv
sudo -u garment /srv/garment/venv/bin/pip install -r /srv/garment/app/requirements.txt
```

## 8. Settings and secrets

```bash
sudo cp /srv/garment/app/deploy/env.example /etc/garment/env
sudo nano /etc/garment/env
```

Fill in `DJANGO_SECRET_KEY`, `DJANGO_ALLOWED_HOSTS` (your domain) and `DB_PASSWORD`. Leave `GSP_PROVIDER=mock` for now. Then lock the file:

```bash
sudo chown root:garment /etc/garment/env && sudo chmod 640 /etc/garment/env
```

## 9. Create the tables and your login

```bash
sudo chmod +x /srv/garment/app/deploy/*.sh
sudo /srv/garment/app/deploy/manage.sh migrate
sudo /srv/garment/app/deploy/manage.sh collectstatic --noinput
sudo /srv/garment/app/deploy/manage.sh createsuperuser
```

## 10. Start the app

```bash
sudo cp /srv/garment/app/deploy/gunicorn.service /etc/systemd/system/garment.service
sudo systemctl daemon-reload
sudo systemctl enable --now garment
sudo systemctl status garment        # should say "active (running)"
```

## 11. Web server and HTTPS

```bash
sudo cp /srv/garment/app/deploy/nginx_site.conf /etc/nginx/sites-available/garment
sudo nano /etc/nginx/sites-available/garment        # replace billing.yourcompany.com with your domain
sudo ln -s /etc/nginx/sites-available/garment /etc/nginx/sites-enabled/garment
sudo rm -f /etc/nginx/sites-enabled/default
sudo nginx -t && sudo systemctl reload nginx
sudo certbot --nginx -d billing.yourcompany.com
```

Open `https://billing.yourcompany.com`, log in with the superuser, add the company, and you are live. Once you are sure HTTPS works, set `HSTS_SECONDS=31536000` in `/etc/garment/env` and run `sudo systemctl restart garment`.

Check the setup with: `sudo /srv/garment/app/deploy/manage.sh check --deploy`

## 12. Backups (do this the same day)

```bash
echo '30 2 * * * root /srv/garment/app/deploy/backup.sh >> /var/log/garment-backup.log 2>&1' | sudo tee /etc/cron.d/garment-backup
sudo /srv/garment/app/deploy/backup.sh        # run once now to test
ls /var/backups/garment
```

This saves the database and the scanned bills every night and keeps 30 days. **A backup on the same server is not enough**: also copy `/var/backups/garment` to another computer or a cloud bucket regularly (for example with `scp` or `rclone`).

To restore into an empty database:

```bash
gunzip -c /var/backups/garment/db-STAMP.sql.gz | sudo -u postgres psql garment
sudo tar -xzf /var/backups/garment/media-STAMP.tar.gz -C /var/lib/garment
```

## 13. Connecting to the real GST system (e-invoice and e-way bill)

The app connects through **Sandbox** (sandbox.co.in), a GST Suvidha Provider. Their documentation is at developer.sandbox.co.in.

1. **Sign up at Sandbox** and get an **API key and secret**.
2. For **each company**, create an **API user** on the GST portals and add the GSP there. Sandbox's guide "Enable API Access on E-Way Bill Portal" shows the exact steps and the GSP name to add. Do the same on the e-invoice portal if the company needs e-invoices. The company's GST login is needed for this.
3. Create the secrets file (outside the project, readable only by the app):

   ```bash
   sudo cp /srv/garment/app/deploy/gsp_secrets.example.json /etc/garment/gsp_secrets.json
   sudo nano /etc/garment/gsp_secrets.json
   sudo chown root:garment /etc/garment/gsp_secrets.json && sudo chmod 640 /etc/garment/gsp_secrets.json
   ```

   Put your API key and secret, keep `"environment": "test"`, and add each company's GSTIN with its API username and password.
4. In `/etc/garment/env` change `GSP_PROVIDER=mock` to `GSP_PROVIDER=sandbox_co_in`, then `sudo systemctl restart garment`.
5. Open a posted sale bill and use **Generate e-way bill**. The red **TEST MODE** note stays on while `environment` is `test`.
6. **Going live:** change `"environment"` to `"live"` and use your live API key. From then on, **every IRN and e-way bill is a real government record**, and it can be cancelled only within 24 hours. Start with one real bill you actually need.

If something is refused, the exact message from the GST system is shown on the bill, and it is also saved under Admin > Compliance logs.

## 14. Updating the app later

Upload the new project zip as in step 6, then:

```bash
sudo -u garment /srv/garment/venv/bin/pip install -r /srv/garment/app/requirements.txt
sudo /srv/garment/app/deploy/manage.sh migrate
sudo /srv/garment/app/deploy/manage.sh collectstatic --noinput
sudo systemctl restart garment
```

Take a backup first (`sudo /srv/garment/app/deploy/backup.sh`).

## When something goes wrong

- **"502 Bad Gateway"**: the app is not running. Run `sudo journalctl -u garment -n 50` to see why.
- **"Bad Request (400)"**: the domain is missing from `DJANGO_ALLOWED_HOSTS`.
- **Login works but forms say "CSRF verification failed"**: open the site with `https://`, and check the domain in `DJANGO_ALLOWED_HOSTS`.
- **Uploads fail**: check `/var/lib/garment/media` is owned by `garment` and the file is under 15 MB.
- After any change in `/etc/garment/env`: `sudo systemctl restart garment`.
