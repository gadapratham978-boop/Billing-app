"""Trial balance laid out as a tree of groups (Balance Sheet / Profit and Loss), every group with its 'Total For' line."""
from datetime import timedelta
from decimal import Decimal

from . import report_calc as rc
from . import reports
from .gst_calc import ZERO
from .models import Account


class G:
    """A group heading with ledgers and sub-groups below it."""
    def __init__(self, name, *kids):
        self.name, self.kids = name, list(kids)

    def add(self, kid):
        self.kids.append(kid)
        return kid


class L:
    """One ledger line. bal = debit minus credit."""
    def __init__(self, name, bal):
        self.name, self.bal = name, bal


def _sum(node):
    """(debit total, credit total) of everything below a node."""
    if isinstance(node, L):
        return (node.bal, ZERO) if node.bal > 0 else (ZERO, -node.bal)
    dr = cr = ZERO
    for k in node.kids:
        a, b = _sum(k)
        dr += a
        cr += b
    return dr, cr


def _flatten(node, level, out, blank_balance=False):
    if isinstance(node, L):
        dr, cr = _sum(node)
        out.append({"level": level, "kind": "leaf", "name": node.name, "bal": node.bal, "dr": dr, "cr": cr})
        return
    out.append({"level": level, "kind": "head", "name": node.name})
    for k in node.kids:
        _flatten(k, level + 1, out)
    if node.kids:
        dr, cr = _sum(node)
        out.append({"level": level, "kind": "total", "name": "Total For: " + node.name,
                    "bal": None if blank_balance else dr - cr, "dr": dr, "cr": cr})


def carry_forward(as_on):
    """Balances carried forward into the financial year of as_on (closing of last year), plus opening stock.
    Returns ([(ledger, group, signed balance)], opening stock, control balance). The control is nil when they tally."""
    accts, balances, mv_before, *_ = reports._balances(as_on)
    groups = dict(Account.Group.choices)
    items = []
    for a in accts:
        if a.code == "OPENING_CTRL":
            continue
        v = a.opening + mv_before.get(a.id, ZERO)
        if v:
            items.append((a.name, groups.get(a.group, a.group), v))
    ostock = reports.stock_at(rc.fy_start(as_on) - timedelta(days=1))
    diff = sum((v for _, _, v in items), ZERO) + ostock
    return items, ostock, (-diff if abs(diff) >= Decimal("0.005") else ZERO)


def build(as_on) -> list:
    accts, balances, *_ = reports._balances(as_on)
    bal = {a.id: balances.get(a.id, ZERO) for a in accts}
    objs = list(Account.objects.select_related("party", "bank"))
    objs.sort(key=lambda a: a.name.lower())

    equity = G("Shareholders Funds", G("Reserves and Surplus", G("Profit/Loss of the Year")))
    reserves = equity.kids[0]
    cash_g, bank_g = G("Cash"), G("Bank")
    fixed, debtors, creditors = G("Fixed Assets"), G("Sundry Debtors"), G("Sundry Creditors")
    loans, misc = G("Loans and Advances"), G("Miscellaneous Expenditure")
    cur_liab = G("Current Liabilities", G("Salaries"), creditors, G("TCS Liability"))
    gst_in = G("GST Input Accounts")
    sales, other_inc = G("Sales"), G("Other Income")
    purchases_g = G("Purchases")
    trading, admin, selling = G("Trading Expenses", purchases_g), G("Administrative Expenses"), G("Selling Expenses")
    inventories = G("Inventories")
    placed = []

    for a in objs:
        b = bal.get(a.id, ZERO)
        system = a.is_system
        party = getattr(a, "party", None) if hasattr(a, "party") else None
        if a.code == "OPENING_CTRL":
            continue                          # worked out below from everything else
        if b == 0 and not (system and a.code not in ("BANK",)):
            continue                          # zero lines are shown only for the system ledgers
        leaf = L(a.name, b)
        code = a.code or ""
        if getattr(a, "tree_group", "") and party is None and not hasattr(a, "bank"):
            placed.append((a.tree_group, a.group, leaf))      # put under the group chosen on the accounting tree
            continue
        if party is not None:
            (debtors if party.kind == "CUSTOMER" else creditors).add(leaf)
        elif a.group == "EQUITY":
            equity.add(leaf)
        elif a.group == "LOAN":
            loans.add(leaf)
        elif a.group == "MISC":
            misc.add(leaf)
        elif a.group == "ASSET":
            if hasattr(a, "bank"):
                bank_g.add(leaf)
            elif code == "CASH":
                cash_g.add(leaf)
            elif code.startswith("IN_"):
                gst_in.add(leaf)
            else:
                fixed.add(leaf)
        elif a.group == "LIABILITY":
            cur_liab.add(leaf)
        elif a.group == "INCOME":
            (sales if code in ("SALES", "SALES_RETURN") else other_inc).add(leaf)
        elif a.group == "EXPENSE":
            if code in ("PURCHASES", "PURCHASE_RETURN"):
                purchases_g.add(leaf)
            elif code in ("ROUND_OFF", "ADJUSTMENT"):
                selling.add(leaf)
            else:
                admin.add(leaf)

    # Stock in Hand is an asset entry at the closing value
    closing_stock = reports.stock_at(as_on)
    inventories.add(L("Stock in Hand", closing_stock))

    # Opening stock (the amount entered on the Stock value page) sits under Purchases
    opening_stock = reports.stock_at(rc.fy_start(as_on) - timedelta(days=1))
    purchases_g.add(L("Opening Stock", opening_stock))          # always shown, with the amount entered on the Stock value page

    # Closing stock is credited in the trading account (it is the stock carried forward)
    trading.add(L("Closing Stock", -closing_stock))

    # Opening Balance Control: only the difference in the balances carried forward from last year
    carried, ostock, control = carry_forward(as_on)
    if control:
        misc.add(L("Opening Balance Control", control))

    current_assets = G("Current Assets",
                       G("Cash and Bank Balances", bank_g, cash_g), fixed, inventories, debtors,
                       G("Tax Accounts", G("TCS From Customer")))
    net_current = G("Net Current Assets", current_assets, loans, cur_liab)
    liabilities = G("Liabilities", equity, G("Loan Funds", G("Secured Loans"), G("Unsecured Loans")))
    assets = G("Assets", net_current, misc, gst_in, G("RCM Input Accounts"))
    balance_sheet = G("Balance Sheet", liabilities, assets)
    incomes = G("Incomes", sales, other_inc)
    expenses = G("Expenses", trading,
                 G("Expenditure Accounts", admin, selling),
                 G("Depreciation"), G("Interest"), G("Taxes"), G("Adjustments"), G("Appropriations"),
                 G("Taxes on Purchases"), G("TCS Expenses"),
                 G("GST Tax Expenses", G("CGST Expenses"), G("IGST Expenses"), G("SGST/UTGST Expenses")))
    root = G("All Accounts", balance_sheet, G("Profit and Loss", incomes, expenses))

    by_name = {}

    def _index(n):
        if isinstance(n, G):
            by_name[n.name] = n
            for k in n.kids:
                _index(k)
    _index(root)
    fallback = {"EQUITY": equity, "LOAN": loans, "MISC": misc, "ASSET": fixed, "LIABILITY": cur_liab,
                "INCOME": other_inc, "EXPENSE": admin}
    for name, grp, leaf in placed:
        by_name.get(name, fallback.get(grp, admin)).add(leaf)

    rows = []
    _flatten(root, 0, rows, blank_balance=False)
    for r in rows:                                   # the grand total carries no balance, as in the sample
        if r["kind"] == "total" and r["name"] == "Total For: All Accounts":
            r["bal"] = None
    dr, cr = _sum(root)
    return {"rows": rows, "control": control, "total_dr": dr, "total_cr": cr}
