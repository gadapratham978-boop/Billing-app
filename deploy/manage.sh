#!/usr/bin/env bash
# Run a Django command on the server with the right settings:   sudo /srv/garment/app/deploy/manage.sh migrate
set -euo pipefail
set -a; . /etc/garment/env; set +a
cd /srv/garment/app
exec sudo -E -u garment /srv/garment/venv/bin/python manage.py "$@"
