"""
Profit & Loss, Balance Sheet and Trial Balance maths. Pure Python (no Django),
so it can be tested on its own. reports.py feeds it data from the database.

Sign convention everywhere: Dr (debit) is positive, Cr (credit) is negative.
"""
from collections import namedtuple
from datetime import date
from decimal import Decimal

ZERO = Decimal("0.00")
# opening: signed opening balance. is_party: True for customer/supplier ledgers.
Acct = namedtuple("Acct", "id name code group opening is_party")
PL_GROUPS = ("INCOME", "EXPENSE")
TRADING_CODES = {"SALES", "SALES_RETURN", "PURCHASES", "PURCHASE_RETURN"}


def fy_start(d: date) -> date:
    """Indian financial year starts on 1 April."""
    return date(d.year if d.month >= 4 else d.year - 1, 4, 1)


def _total(pairs) -> Decimal:
    return sum((amount for _, amount in pairs), ZERO)


# ------------------------------------------------------------------ profit & loss
def build_profit_loss(accts, movement, opening_stock, closing_stock) -> dict:
    """
    movement: {account_id: signed movement inside the period}
    Stock is not kept in the ledger, so opening/closing stock are values the user enters.
    """
    mv = lambda a: movement.get(a.id, ZERO)
    code_mv = {a.code: mv(a) for a in accts if a.code}

    sales = -(code_mv.get("SALES", ZERO) + code_mv.get("SALES_RETURN", ZERO))
    purchases = code_mv.get("PURCHASES", ZERO) + code_mv.get("PURCHASE_RETURN", ZERO)
    cogs = opening_stock + purchases - closing_stock
    gross = sales - cogs

    other_income, expenses = [], []
    for a in accts:
        if a.code in TRADING_CODES or mv(a) == 0:
            continue
        if a.group == "INCOME":
            other_income.append((a.name, -mv(a)))
        elif a.group == "EXPENSE":
            expenses.append((a.name, mv(a)))
    expenses.sort(key=lambda x: -x[1])
    other_income.sort(key=lambda x: -x[1])

    total_other, total_exp = _total(other_income), _total(expenses)
    return {
        "sales": sales, "purchases": purchases,
        "opening_stock": opening_stock, "closing_stock": closing_stock,
        "cogs": cogs, "gross": gross,
        "other_income": other_income, "total_other_income": total_other,
        "expenses": expenses, "total_expenses": total_exp,
        "net": gross + total_other - total_exp,
    }


def profit_parts(accts, mv_before, mv_current, stock_before, stock_end):
    """
    Split the profit for the balance sheet:
      retained = profit of all earlier years
      current  = profit of the current financial year
    """
    pl = [a for a in accts if a.group in PL_GROUPS]
    retained = -sum((a.opening + mv_before.get(a.id, ZERO) for a in pl), ZERO) + stock_before
    current = -sum((mv_current.get(a.id, ZERO) for a in pl), ZERO) + stock_end - stock_before
    return retained, current


# ------------------------------------------------------------------ balance sheet
def build_balance_sheet(accts, balances, stock, retained, current) -> dict:
    """
    balances: {account_id: signed balance on the date = opening + all movements up to it}
    A balance's sign decides its side: a customer with an advance (credit) is shown
    as a liability, a supplier we have overpaid is shown as an asset, and so on.
    """
    debtors, creditors, assets, liabilities, capital, loans, misc = [], [], [], [], [], [], []
    for a in accts:
        if a.group in PL_GROUPS:
            continue
        b = balances.get(a.id, ZERO)
        if b == 0:
            continue
        if a.group == "EQUITY":
            capital.append((a.name, -b))
        elif a.group == "LOAN":          # loans & advances given: debit = they owe us (asset)
            (loans if b > 0 else liabilities).append((a.name, abs(b)))
        elif a.group == "MISC":          # miscellaneous expenditure (asset): debit = asset
            (misc if b > 0 else liabilities).append((a.name, abs(b)))
        elif a.is_party:
            (debtors if b > 0 else creditors).append((a.name, abs(b)))
        elif b > 0:
            assets.append((a.name, b))
        else:
            liabilities.append((a.name, -b))

    # Opening balances rarely balance by themselves (we usually only know the parties'
    # dues). The difference is the owner's capital, so the sheet is complete.
    opening_diff = sum((a.opening for a in accts), ZERO)
    if opening_diff != 0:
        capital.append(("Capital / opening balance difference", opening_diff))

    for lst in (debtors, creditors, assets, liabilities, capital, loans, misc):
        lst.sort(key=lambda x: -x[1])

    liab_total = (_total(capital) + retained + current
                  + _total(creditors) + _total(liabilities))
    asset_total = stock + _total(debtors) + _total(assets) + _total(loans) + _total(misc)
    return {
        "capital": capital, "retained": retained, "current": current,
        "creditors": creditors, "liabilities": liabilities, "loans": loans, "total_loans": _total(loans), "misc": misc, "total_misc": _total(misc),
        "stock": stock, "debtors": debtors, "assets": assets,
        "total_creditors": _total(creditors), "total_debtors": _total(debtors),
        "total_capital": _total(capital),
        "total_liabilities": liab_total, "total_assets": asset_total,
        "difference": asset_total - liab_total,
    }


# ------------------------------------------------------------------ trial balance
def build_trial_balance(accts, balances) -> dict:
    rows = []
    for a in accts:
        b = balances.get(a.id, ZERO)
        if b != 0:
            rows.append((a.name, a.group, b if b > 0 else ZERO, -b if b < 0 else ZERO))
    rows.sort(key=lambda r: (r[1], r[0]))
    diff = sum((a.opening for a in accts), ZERO)
    if diff != 0:
        rows.append(("Opening balance difference", "", -diff if diff < 0 else ZERO, diff if diff > 0 else ZERO))
    return {"rows": rows,
            "total_dr": sum((r[2] for r in rows), ZERO),
            "total_cr": sum((r[3] for r in rows), ZERO)}


# ------------------------------------------------------------------ ageing
AGE_LABELS = ("0-30 days", "31-60 days", "61-90 days", "Over 90 days")


def age_bucket(days: int) -> int:
    """Which column an unpaid bill falls in, by days since the bill date."""
    return 0 if days <= 30 else 1 if days <= 60 else 2 if days <= 90 else 3
