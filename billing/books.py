"""Accounting basics: own ledgers, journal vouchers, voucher print, year-end lock, backup and data import."""
import csv
import io
import os
import sqlite3
import tempfile
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q, Sum
from django.http import FileResponse, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.timezone import localdate
from django.views.decorators.http import require_POST

from . import gstin as gstin_check
from . import reports, services
from .gst_calc import ZERO
from .helpers import STATES, drcr
from .models import (Account, Company, Expense, Invoice, Item, Party, Payment, Voucher, VoucherLine)
from . import master_tree
from .views import _divisions, _division_of, _errs, _num, _parse_date, _party_save, ledger_ranges, safe_next


# =============================================================== ledgers
def _ledger_kind(a):
    if hasattr(a, "party"):
        return "Party"
    if hasattr(a, "bank"):
        return "Bank"
    return "System" if a.is_system else "Own"


@login_required
def master_tree_view(request):
    """Masters > Accounting tree: all groups, ledgers, parties, banks and items in the standard order."""
    for code in ("LOANS_ADV", "JOURNAL_CTRL", "GST_PAYABLE", "IN_ITC", "IN_CGST", "IN_SGST", "IN_IGST", "OUT_CGST", "OUT_SGST", "OUT_IGST"):
        services.system_account(code)
    services.sync_opening_control()
    tree = master_tree.build(getattr(request, "role", "OWNER"))
    return render(request, "billing/master_tree.html", {"root": tree["root"], "flat": tree["flat"], "as_on": localdate()})


@login_required
def ledger_list(request):
    q = request.GET.get("q", "").strip()
    group = request.GET.get("group", "")
    with_parties = request.GET.get("parties") == "1"
    for code in ("LOANS_ADV", "JOURNAL_CTRL", "GST_PAYABLE", "IN_ITC", "IN_CGST", "IN_SGST", "IN_IGST", "OUT_CGST", "OUT_SGST", "OUT_IGST"):
        services.system_account(code)      # make sure these ledgers exist, so an opening balance can be entered
    services.sync_opening_control()
    accounts = Account.objects.select_related("party", "bank")
    if q:
        accounts = accounts.filter(Q(name__icontains=q) | Q(code__icontains=q))
    if group in Account.Group.values:
        accounts = accounts.filter(group=group)
    if not with_parties:
        accounts = accounts.filter(party__isnull=True)
    sums = {r["account"]: r for r in VoucherLine.objects.values("account").annotate(dr=Sum("debit"), cr=Sum("credit"))}
    rows, t_open, t_dr, t_cr, t_close = [], ZERO, ZERO, ZERO, ZERO
    for a in accounts:
        s = sums.get(a.pk, {})
        dr, cr = s.get("dr") or ZERO, s.get("cr") or ZERO
        opening = a.opening_balance if a.opening_side == "DR" else -a.opening_balance
        close = opening + dr - cr
        rows.append({"a": a, "kind": _ledger_kind(a), "opening": opening, "dr": dr, "cr": cr, "close": close,
                     "used": a.pk in sums})
        t_open += opening; t_dr += dr; t_cr += cr; t_close += close
    stock_row = None
    if (not q or q.lower() in "stock in hand") and group in ("", "ASSET"):
        from datetime import timedelta
        from . import report_calc as rc, reports
        today = localdate()
        stock_row = {"opening": reports.stock_at(rc.fy_start(today) - timedelta(days=1)), "close": reports.stock_at(today)}
    return render(request, "billing/ledger_list.html", {
         "stock_row": stock_row, "rows": rows, "q": q, "group": group, "with_parties": with_parties, "groups": Account.Group.choices,
        "t_open": t_open, "t_dr": t_dr, "t_cr": t_cr, "t_close": t_close, "drcr": drcr})


def _ledger_form(a=None, post=None, initial=None):
    keys = ("name", "code", "group", "opening_balance", "opening_side", "tree_group")
    if post is not None:
        return {k: (post.get(k) or "").strip() for k in keys}
    if a is None:
        form = {"name": "", "code": "", "group": "EXPENSE", "opening_balance": "0", "opening_side": "DR", "tree_group": ""}
        form.update(initial or {})
        return form
    return {k: str(getattr(a, k) or "") for k in keys}


@login_required
def ledger_edit(request, pk=None):
    account = get_object_or_404(Account, pk=pk) if pk else None
    locked = bool(account and (account.is_system or hasattr(account, "party") or hasattr(account, "bank")))
    initial = {}
    if account is None and request.method == "GET":          # opened from a branch of the accounting tree
        g, t = request.GET.get("group", ""), request.GET.get("tree", "")
        if g in Account.Group.values:
            initial["group"] = g
            if master_tree.valid_place(g, t):
                initial["tree_group"] = t
    form = _ledger_form(account, request.POST if request.method == "POST" else None, initial)
    if request.method == "POST":
        if locked:        # name, group and code are fixed (their boxes are greyed out, so the browser does not send them)
            form["name"], form["group"], form["code"] = account.name, account.group, account.code or ""
        try:
            if not form["name"]:
                raise ValidationError("Enter the ledger name.")
            clash = Account.objects.filter(name__iexact=form["name"])
            if account:
                clash = clash.exclude(pk=account.pk)
            if clash.exists():
                raise ValidationError(f"A ledger called '{form['name']}' already exists.")
            if form["group"] not in Account.Group.values:
                raise ValidationError("Choose the group.")
            if account is not None and account.code == "OPENING_CTRL":
                raise ValidationError("The Opening Balance Control is worked out automatically from all other opening balances.")
            opening = _num(form["opening_balance"], "Opening balance")
            if opening < 0:
                raise ValidationError("Opening balance cannot be negative. Use the Cr option instead.")
            side = "CR" if form["opening_side"] == "CR" else "DR"
            if account is None:
                account = Account(name=form["name"], group=form["group"])
            if not locked:
                account.name, account.group = form["name"], form["group"]
                account.code = form["code"] or None
                account.tree_group = form["tree_group"] if master_tree.valid_place(account.group, form["tree_group"]) else ""
            account.opening_balance, account.opening_side = opening, side
            account.save()
            messages.success(request, f"Saved {account.name}.")
            return redirect(safe_next(request) or "ledger_list")
        except ValidationError as e:
            messages.error(request, _errs(e))
    return render(request, "billing/ledger_form.html", {
        "form": form, "account": account, "locked": locked, "groups": Account.Group.choices,
        "tree_groups": master_tree.groups_for_ledgers(), "back": safe_next(request, ""),
        "has_entries": bool(account and account.entries.exists())})


@login_required
@require_POST
def ledger_delete(request, pk):
    account = get_object_or_404(Account, pk=pk)
    if account.is_system or hasattr(account, "party") or hasattr(account, "bank"):
        messages.error(request, "System, party and bank ledgers cannot be deleted.")
    elif account.entries.exists():
        messages.error(request, "This ledger has entries, so it cannot be deleted. Make it unused by moving the entries first.")
    else:
        name = account.name
        account.delete()
        messages.success(request, f"Deleted the ledger {name}.")
    return redirect(safe_next(request) or "ledger_list")


@login_required
def ledger_statement(request, pk):
    account = get_object_or_404(Account, pk=pk)
    today = localdate()
    fy = today.year if today.month >= 4 else today.year - 1
    start = _parse_date(request.GET.get("from"), date(fy, 4, 1))
    end = _parse_date(request.GET.get("to"), today)
    division = _division_of(request.GET.get("division"))
    stmt = services.ledger_statement(account, start, end, division)
    for r in stmt["rows"]:
        r["bal_txt"] = drcr(r["balance"])
    return render(request, "billing/ledger_statement.html", {
        "account": account, "start": start, "end": end, "rows": stmt["rows"], "division": division,
        "divisions": _divisions(), "company": request.company, "ranges": ledger_ranges(today),
        "opening_txt": drcr(stmt["opening"]), "closing_txt": drcr(stmt["closing"]),
        "total_debit": sum((r["debit"] for r in stmt["rows"]), ZERO),
        "total_credit": sum((r["credit"] for r in stmt["rows"]), ZERO)})


# =============================================================== journal voucher
def _journal_post(request):
    p = request.POST
    try:
        on_date = date.fromisoformat(p.get("date", ""))
    except ValueError:
        raise ValidationError("Enter a valid date.")
    ids, drs, crs, memos, refs = (p.getlist(k) for k in ("account", "debit", "credit", "memo", "ref_no"))
    accounts = {str(a.pk): a for a in Account.objects.all()}
    entries = []
    for n, acc_id in enumerate(ids):
        d = _num(drs[n] if n < len(drs) else "", "Debit")
        c = _num(crs[n] if n < len(crs) else "", "Credit")
        if not acc_id and not d and not c:
            continue
        if acc_id not in accounts:
            raise ValidationError(f"Line {n + 1}: choose the account.")
        if d and c:
            raise ValidationError(f"Line {n + 1}: enter either a debit or a credit, not both.")
        if not d and not c:
            raise ValidationError(f"Line {n + 1}: enter an amount.")
        entries.append((accounts[acc_id], "DR" if d else "CR", d or c, (memos[n] if n < len(memos) else "").strip(),
                        (refs[n] if n < len(refs) else "").strip()))
    return on_date, entries


def _journal_context(request, voucher=None, post=None):
    accounts = list(Account.objects.select_related("party", "bank").order_by("name"))
    groups = {"Ledgers": [], "Parties (debtors and creditors)": [], "Bank and cash": []}
    for a in accounts:
        key = "Parties (debtors and creditors)" if hasattr(a, "party") else "Bank and cash" if (hasattr(a, "bank") or a.code == "CASH") else "Ledgers"
        groups[key].append(a)
    if post is not None:
        rows = [{"account": a, "debit": d, "credit": c, "memo": m, "ref_no": r}
                for a, d, c, m, r in zip(post.getlist("account"), post.getlist("debit"), post.getlist("credit"),
                                         post.getlist("memo"), post.getlist("ref_no"))]
        head = {"date": post.get("date", ""), "narration": post.get("narration", ""), "remarks": post.get("remarks", ""),
                "division": post.get("division", "")}
    elif voucher is not None:
        rows = [{"account": str(l.account_id), "debit": str(l.debit) if l.debit else "",
                 "credit": str(l.credit) if l.credit else "", "memo": l.memo, "ref_no": l.ref_no} for l in voucher.lines.all()]
        head = {"date": voucher.date.isoformat(), "narration": voucher.narration, "remarks": voucher.remarks,
                "division": str(voucher.division_id or "")}
    else:
        rows = [{"account": "", "debit": "", "credit": "", "memo": "", "ref_no": ""} for _ in range(2)]
        head = {"date": localdate().isoformat(), "narration": "", "remarks": "", "division": ""}
    while len(rows) < 2:
        rows.append({"account": "", "debit": "", "credit": "", "memo": "", "ref_no": ""})
    try:
        on_date = date.fromisoformat(head["date"])
    except ValueError:
        on_date = localdate()
    number = voucher.number if voucher else services.peek_number("V_JOURNAL", on_date, services.VOUCHER_PREFIX["JOURNAL"])
    return {"groups": groups.items(), "rows": rows, "head": head, "divisions": _divisions(), "voucher": voucher,
            "voucher_no": number}


@login_required
def journal_edit(request, pk=None):
    voucher = get_object_or_404(Voucher, pk=pk, voucher_type="JOURNAL") if pk else None
    post = None
    if request.method == "POST":
        try:
            on_date, entries = _journal_post(request)
            v = services.save_journal(on_date, request.POST.get("narration", "").strip()[:300], entries, request.user,
                                      _division_of(request.POST.get("division")),
                                      request.POST.get("remarks", "").strip(), existing=voucher)
            messages.success(request, f"{'Saved' if voucher else 'Posted'} journal {v.number}.")
            return redirect("voucher_print", pk=v.pk)
        except ValidationError as e:
            messages.error(request, _errs(e))
            post = request.POST
    return render(request, "billing/journal_form.html", _journal_context(request, voucher, post))


NOTE_KINDS = {
    "customer-credit": dict(title="Customer credit note", kind="CUSTOMER", side="CR", code="SALES_RETURN",
                            help="Reduces what the customer owes you: a sales return, a discount or a rate difference you allow. "
                                 "The customer's account is credited and the ledger you choose is debited."),
    "customer-debit": dict(title="Customer debit note", kind="CUSTOMER", side="DR", code="SALES",
                           help="Increases what the customer owes you: interest, extra charges or a rate difference you charge. "
                                "The customer's account is debited and the ledger you choose is credited."),
    "supplier-credit": dict(title="Supplier credit note", kind="SUPPLIER", side="CR", code="PURCHASES",
                            help="Increases what you owe the supplier: extra charges or a rate difference they charge. "
                                 "The supplier's account is credited and the ledger you choose is debited."),
    "supplier-debit": dict(title="Supplier debit note", kind="SUPPLIER", side="DR", code="PURCHASE_RETURN",
                           help="Reduces what you owe the supplier: a purchase return, a shortage or a quality claim. "
                                "The supplier's account is debited and the ledger you choose is credited."),
}


@login_required
def journal_note(request, kind):
    """Customer / supplier debit and credit notes, kept with the journal entries (they post as a journal voucher)."""
    spec = NOTE_KINDS.get(kind)
    if spec is None:
        messages.error(request, "Unknown note type.")
        return redirect("journal_new")
    parties = list(Party.objects.filter(kind=spec["kind"], is_active=True).order_by("name"))
    form = {"date": localdate().isoformat(), "party": "", "ref": "", "amount": "", "ledger": "", "reason": "",
            "remarks": "", "division": ""}
    if request.method == "POST":
        form = {k: (request.POST.get(k) or "").strip() for k in form}
        try:
            try:
                on_date = date.fromisoformat(form["date"])
            except ValueError:
                raise ValidationError("Enter a valid date.")
            party = next((p for p in parties if str(p.pk) == form["party"]), None)
            if party is None:
                raise ValidationError("Choose the " + ("customer." if spec["kind"] == "CUSTOMER" else "supplier."))
            amount = _num(form["amount"], "Amount")
            if amount <= 0:
                raise ValidationError("Enter the amount of the note.")
            other = next((a for a in Account.objects.filter(party__isnull=True) if str(a.pk) == form["ledger"]), None)
            if other is None:
                raise ValidationError("Choose the ledger on the other side of the note.")
            if other.code == "OPENING_CTRL":
                raise ValidationError("The Opening Balance Control cannot be used here.")
            side, opp = spec["side"], "CR" if spec["side"] == "DR" else "DR"
            memo = spec["title"] + (f" against {form['ref']}" if form["ref"] else "")
            narration = f"{spec['title']} - {party.name}" + (f": {form['reason']}" if form["reason"] else "")
            v = services.save_journal(
                on_date, narration[:300],
                [(party.account, side, amount, memo[:200], form["ref"]), (other, opp, amount, memo[:200], form["ref"])],
                request.user, _division_of(form["division"]), form["remarks"])
            messages.success(request, f"Posted {spec['title'].lower()} {v.number} for {party.name}.")
            return redirect("voucher_print", pk=v.pk)
        except ValidationError as e:
            messages.error(request, _errs(e))
    if not form["ledger"]:
        form["ledger"] = str(services.system_account(spec["code"]).pk)
    groups = {}
    for a in Account.objects.filter(party__isnull=True).exclude(code="OPENING_CTRL").order_by("name"):
        groups.setdefault(a.get_group_display(), []).append(a)
    number = services.peek_number("V_JOURNAL", localdate(), services.VOUCHER_PREFIX["JOURNAL"])
    return render(request, "billing/note_form.html", {
        "spec": spec, "kind": kind, "form": form, "parties": parties, "groups": groups.items(),
        "divisions": _divisions(), "voucher_no": number, "kinds": NOTE_KINDS.items()})


@login_required
def voucher_print(request, pk):
    v = get_object_or_404(Voucher, pk=pk)
    lines = list(v.lines.select_related("account"))
    return render(request, "billing/voucher_print.html", {
        "v": v, "lines": lines, "company": request.company,
        "total_debit": sum((l.debit for l in lines), ZERO), "total_credit": sum((l.credit for l in lines), ZERO),
        "editable": v.voucher_type == "JOURNAL"})


# =============================================================== year-end / lock
@login_required
def year_end(request):
    company = request.company
    if request.method == "POST":
        try:
            if request.POST.get("action") == "unlock":
                company.books_locked_till = None
                messages.success(request, "The books are unlocked.")
            else:
                d = date.fromisoformat(request.POST.get("lock_date", ""))
                if d > localdate():
                    raise ValidationError("You cannot lock books beyond today.")
                company.books_locked_till = d
                messages.success(request, f"The books are locked up to {d:%d-%m-%Y}.")
            company.save(update_fields=["books_locked_till"])
        except ValueError:
            messages.error(request, "Enter a valid date.")
        except ValidationError as e:
            messages.error(request, _errs(e))
        return redirect("year_end")
    today = localdate()
    this_fy = today.year if today.month >= 4 else today.year - 1
    lock = company.books_locked_till
    rows, t_sales, t_purch, t_net = [], ZERO, ZERO, ZERO
    for y in range(this_fy, this_fy - 6, -1):
        start, end = date(y, 4, 1), date(y + 1, 3, 31)
        r = reports.profit_and_loss(start, min(end, today))
        rows.append({"label": f"{y}-{str(y + 1)[2:]}", "end": end, "sales": r["sales"], "purchases": r["purchases"],
                     "net": r["net"], "closing": r["closing_stock"],
                     "locked": bool(lock and lock >= end), "part": bool(lock and start <= lock < end)})
        t_sales += r["sales"]; t_purch += r["purchases"]; t_net += r["net"]
    return render(request, "billing/year_end.html", {
        "rows": rows, "lock": lock, "t_sales": t_sales, "t_purch": t_purch, "t_net": t_net,
        "suggest": date(this_fy, 3, 31), "lock_value": (lock or date(this_fy, 3, 31)).isoformat(),
        "company": company})


# =============================================================== backup
def _db_path():
    db = settings.DATABASES["default"]
    return db["NAME"] if "sqlite" in db["ENGINE"] else None


@login_required
def backup_home(request):
    path = _db_path()
    size = os.path.getsize(path) if path and os.path.exists(path) else None
    counts = [("Parties", Party.objects.count()), ("Items", Item.objects.count()), ("Bills", Invoice.objects.count()),
              ("Payments", Payment.objects.count()), ("Expenses", Expense.objects.count()),
              ("Vouchers", Voucher.objects.count())]
    from . import autobackup
    return render(request, "billing/backup_home.html", {
        "auto": autobackup.files(), "auto_keep": autobackup.KEEP,
        "auto_folder": str(autobackup.folder() or ""), "supported": path is not None, "size_mb": round(size / 1048576, 2) if size else None,
        "extra_folder": autobackup.extra_folder(), "extra_status": autobackup.extra_status(), "extra_files": autobackup.extra_files()[:10],
        "counts": counts, "total_count": sum(c for _, c in counts), "db_name": os.path.basename(path) if path else ""})


@login_required
@require_POST
def backup_now(request):
    from . import autobackup
    path = autobackup.run()
    if path:
        messages.success(request, f"Backup saved: {path}")
    else:
        messages.error(request, "Backup from here works for the SQLite database only.")
    return redirect("backup_home")


def _media_root():
    root = getattr(settings, "MEDIA_ROOT", None)
    return os.path.abspath(str(root)) if root else None


@login_required
def backup_download(request):
    """One .zip with the whole database plus uploaded files, ready to restore on any other computer."""
    import zipfile
    path = _db_path()
    if not path:
        messages.error(request, "Backup from here works for the SQLite database only.")
        return redirect("backup_home")
    from . import autobackup
    out = tempfile.NamedTemporaryFile(suffix=".zip", delete=False)
    out.close()
    stamp = datetime.now()
    autobackup.build_zip(out.name, stamp)
    f = open(out.name, "rb")
    resp = FileResponse(f, as_attachment=True, filename=f"backup_{stamp:%Y%m%d_%H%M}.zip")
    resp._resource_closers.append(lambda: os.path.exists(out.name) and os.remove(out.name))
    return resp


@login_required
@require_POST
def backup_folder(request):
    """Choose (or clear) the extra folder where every automatic backup is also copied: pen drive, OneDrive, Google Drive."""
    from . import autobackup
    path = request.POST.get("folder", "").strip().strip('"')
    if path and not os.path.isabs(path):
        messages.error(request, "Type the full folder path, for example D:\\BillingBackup or C:\\Users\\you\\OneDrive\\BillingBackup.")
        return redirect("backup_home")
    autobackup.set_extra_folder(path)
    if not path:
        messages.success(request, "Extra backup folder removed.")
    else:
        done = autobackup.copy_extra()
        if done:
            messages.success(request, f"Saved a backup in {path} now. From now on every automatic backup is copied there too.")
        else:
            messages.error(request, "Folder saved, but the test copy failed: " + autobackup.extra_status())
    return redirect("backup_home")


@login_required
@require_POST
def backup_restore(request):
    """Replace this computer's data with a backup .zip (or a bare .sqlite3) made by 'Download a backup'."""
    import zipfile
    from django.db import connections
    path = _db_path()
    up = request.FILES.get("file")
    if not path:
        messages.error(request, "Restore from here works for the SQLite database only.")
        return redirect("backup_home")
    if not up:
        messages.error(request, "Choose a backup file first.")
        return redirect("backup_home")
    if request.POST.get("confirm", "").strip().upper() != "RESTORE":
        messages.error(request, "Type RESTORE in the box to confirm. Nothing was changed.")
        return redirect("backup_home")
    work = tempfile.mkdtemp()
    raw = os.path.join(work, "upload")
    with open(raw, "wb") as fh:
        for chunk in up.chunks():
            fh.write(chunk)
    db_file, media_files = raw, []
    try:
        if zipfile.is_zipfile(raw):
            z = zipfile.ZipFile(raw)
            names = z.namelist()
            if "database.sqlite3" not in names:
                raise ValidationError("This zip is not a backup made by this app (database.sqlite3 is missing).")
            db_file = os.path.join(work, "database.sqlite3")
            with open(db_file, "wb") as fh:
                fh.write(z.read("database.sqlite3"))
            media_files = [n for n in names if n.startswith("media/") and not n.endswith("/")]
        else:
            z = None
        probe = sqlite3.connect(db_file)
        try:
            ok = probe.execute("select count(*) from sqlite_master where name='billing_invoice'").fetchone()[0]
        except sqlite3.DatabaseError:
            ok = 0
        finally:
            probe.close()
        if not ok:
            raise ValidationError("This file is not a backup of this billing app.")
        from . import autobackup
        autobackup.run()                                   # safety copy of what is here now
        src, dst = sqlite3.connect(db_file), sqlite3.connect(path)
        try:
            src.backup(dst)
        finally:
            dst.close(); src.close()
        connections.close_all()
        restored_files = 0
        media = _media_root()
        if z and media_files and media:
            for n in media_files:
                target = os.path.abspath(os.path.join(media, *n[len("media/"):].split("/")))
                if not target.startswith(media + os.sep):
                    continue                               # ignore anything trying to leave the media folder
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with open(target, "wb") as fh:
                    fh.write(z.read(n))
                restored_files += 1
        messages.success(request, "Backup restored. If you see a database error, run: python manage.py migrate. "
                                  f"Uploaded files restored: {restored_files}. Log in with the users from the backup.")
    except ValidationError as e:
        messages.error(request, e.messages[0])
    except (zipfile.BadZipFile, sqlite3.DatabaseError) as e:
        messages.error(request, f"Could not read that backup file ({e}).")
    finally:
        import shutil
        shutil.rmtree(work, ignore_errors=True)
    return redirect("backup_home")


# =============================================================== import
PARTY_COLS = ["Name", "Type (Debtor/Creditor)", "GSTIN", "State code", "Address", "City", "Pincode", "Phone", "Email",
              "Credit days", "Credit limit", "Opening balance", "Opening side (Dr/Cr)"]
ITEM_COLS = ["Name", "Design no", "HSN code", "Unit (PCS/DZN/SET/MTR/KGS)", "GST %", "Sale price", "Purchase price"]
SAMPLES = {
    "parties": (PARTY_COLS, ["ABC Traders", "Debtor", "36ABCDE1234F1Z5", "36", "Plot 2, Ameerpet", "Hyderabad", "500016",
                             "9885125305", "", 30, 100000, 12500, "Dr"]),
    "items": (ITEM_COLS, ["Cotton shirt", "829", "6205", "PCS", 5, 450, 300]),
}


@login_required
def import_home(request):
    return render(request, "billing/import_home.html", {"result": request.session.pop("import_result", None)})


@login_required
def import_sample(request, kind):
    from openpyxl import Workbook
    if kind not in SAMPLES:
        return redirect("import_home")
    cols, example = SAMPLES[kind]
    wb = Workbook()
    ws = wb.active
    ws.title = kind.title()
    ws.append(cols)
    ws.append(example)
    buf = io.BytesIO()
    wb.save(buf)
    resp = HttpResponse(buf.getvalue(), content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    resp["Content-Disposition"] = f'attachment; filename="sample_{kind}.xlsx"'
    return resp


def _read_rows(upload):
    """Rows of a .xlsx or .csv upload as dicts keyed by lower-case heading."""
    name = upload.name.lower()
    if name.endswith(".csv"):
        text = upload.read().decode("utf-8-sig", "replace")
        raw = list(csv.reader(io.StringIO(text)))
    else:
        from openpyxl import load_workbook
        wb = load_workbook(upload, read_only=True, data_only=True)
        raw = [list(r) for r in wb.active.iter_rows(values_only=True)]
    if not raw:
        return []
    heads = [str(h or "").strip().lower() for h in raw[0]]
    out = []
    for n, r in enumerate(raw[1:], start=2):
        if not any(str(c or "").strip() for c in r):
            continue
        out.append((n, {heads[i]: ("" if c is None else str(c).strip()) for i, c in enumerate(r) if i < len(heads)}))
    return out


def _g(row, *keys):
    for k in keys:
        for h, v in row.items():
            if h == k.lower() or h.startswith(k.lower()):
                return v
    return ""


def _whole(text):
    return text[:-2] if text.endswith(".0") else text


@login_required
@require_POST
def import_run(request):
    kind = request.POST.get("kind")
    upload = request.FILES.get("file")
    if kind not in SAMPLES or not upload:
        messages.error(request, "Choose what to import and attach the file.")
        return redirect("import_home")
    try:
        rows = _read_rows(upload)
    except Exception:
        messages.error(request, "Could not read that file. Use the sample .xlsx or a .csv with the same headings.")
        return redirect("import_home")
    results, added = [], 0
    for n, row in rows:
        name = _g(row, "name")
        try:
            with transaction.atomic():
                if kind == "parties":
                    side = _g(row, "opening side").lower()
                    form = {"name": name, "kind": "SUPPLIER" if _g(row, "type").lower().startswith("c") else "CUSTOMER",
                            "gstin": _g(row, "gstin").upper(), "state_code": _whole(_g(row, "state")),
                            "address_line": _g(row, "address"), "city": _g(row, "city"), "pincode": _whole(_g(row, "pincode")),
                            "phone": _whole(_g(row, "phone")), "email": _g(row, "email"),
                            "credit_days": _whole(_g(row, "credit days") or "0"), "credit_limit": _g(row, "credit limit") or "0",
                            "opening_balance": _g(row, "opening balance") or "0",
                            "opening_side": "CR" if side.startswith("c") else "DR", "is_active": True}
                    _party_save(request, Party(), form)
                else:
                    if not name:
                        raise ValidationError("Name is empty.")
                    unit = (_g(row, "unit") or "PCS").upper()[:3]
                    if unit not in Item.Unit.values:
                        raise ValidationError(f"Unit '{unit}' is not one of PCS, DZN, SET, MTR, KGS.")
                    design = _whole(_g(row, "design"))
                    if Item.objects.filter(name__iexact=name, design_no__iexact=design).exists():
                        raise ValidationError("This item already exists.")
                    item = Item(name=name, design_no=design, hsn_code=_whole(_g(row, "hsn")), unit=unit,
                                gst_rate=_num(_g(row, "gst"), "GST %"), sale_price=_num(_g(row, "sale"), "Sale price"),
                                purchase_price=_num(_g(row, "purchase"), "Purchase price"))
                    item.clean()
                    item.save()
            results.append((n, name, "Added", True))
            added += 1
        except ValidationError as e:
            results.append((n, name, _errs(e), False))
        except (InvalidOperation, ValueError) as e:
            results.append((n, name, f"Could not read a number: {e}", False))
    request.session["import_result"] = {"kind": kind, "rows": results, "added": added, "skipped": len(results) - added}
    return redirect("import_home")
