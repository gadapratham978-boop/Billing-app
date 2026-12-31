# Billing App

A billing and accounts web app for garment businesses, built with Python and Django. It runs on a local server and opens in any browser on the same network.

## What it does
- **Bills:** sale, purchase, return and proforma bills, with size and colour entry and recurring bills.
- **Accounts:** double-entry ledger, Profit & Loss, Balance Sheet, ageing and sales reports.
- **Stock and products:** one barcode per product, a group and sub-group tree, barcode labels and a barcode scan page.
- **GST:** GSTR-3B, GSTR-2B matching, e-invoice and e-way bill support through a GST provider.
- **Excel import and export:** products, purchase (P.T.) files, bank statements and Tally export, with column settings you can change.
- **Multi-company:** each company's books are kept separate, with user permissions.

## Built with
Python, Django, SQLite, HTML, CSS, JavaScript, openpyxl.

## Screenshots
<!-- Add 3-4 screenshots here with any real names and amounts hidden -->

## Run it locally
```
python -m venv venv
venv\Scripts\activate
pip install -r requirements.txt
python manage.py makemigrations billing
python manage.py migrate
python manage.py createsuperuser
python manage.py runserver 0.0.0.0:8000
```
Then open http://127.0.0.1:8000 in a browser. Other computers on the same wifi can open it using the server computer's address.

## Folders
- `billing/` is the main app: models, views, reports, templates.
- `config/` has the Django settings.
- `server/` has the Windows scripts that start, stop and update the server.
- `deploy/` has example
