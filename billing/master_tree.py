"""The accounting tree (Masters > Accounting tree): every group in the standard order, with all ledgers,
parties, bank accounts and items of the company placed in it. Each branch knows what can be added to it."""
from urllib.parse import quote

from django.urls import reverse
from django.utils.timezone import localdate

from . import reports
from .gst_calc import ZERO
from .helpers import drcr
from .models import Account, Item

# (group name, Account.Group that may be kept directly in it or "PARTY" / None, [sub groups])
SPEC = ("All Accounts", None, [
    ("Balance Sheet", None, [
        ("Liabilities", "LIABILITY", [
            ("Shareholders Funds", "EQUITY", [("Reserves and Surplus", "EQUITY", [])]),
            ("Loan Funds", "LIABILITY", [("Secured Loans", "LIABILITY", []), ("Unsecured Loans", "LIABILITY", [])]),
        ]),
        ("Assets", "ASSET", [
            ("Net Current Assets", None, [
                ("Current Assets", "ASSET", [
                    ("Cash and Bank Balances", None, [("Bank", "ASSET", []), ("Cash", "ASSET", [])]),
                    ("Fixed Assets", "ASSET", []),
                    ("Inventories", None, []),
                    ("Sundry Debtors", "PARTY", []),
                    ("Tax Accounts", "ASSET", [("TCS From Customer", "ASSET", [])]),
                ]),
                ("Loans and Advances", "LOAN", []),
                ("Current Liabilities", "LIABILITY", [
                    ("Salaries", "LIABILITY", []), ("Sundry Creditors", "PARTY", []), ("TCS Liability", "LIABILITY", [])]),
            ]),
            ("Miscellaneous Expenditure", "MISC", []),
            ("RCM Input Accounts", "ASSET", []),
            ("GST Input Accounts", "ASSET", []),
        ]),
    ]),
    ("Profit and Loss", None, [
        ("Incomes", "INCOME", [("Sales", "INCOME", []), ("Other Income", "INCOME", [])]),
        ("Expenses", "EXPENSE", [
            ("Trading Expenses", "EXPENSE", [("Purchases", "EXPENSE", [])]),
            ("Expenditure Accounts", "EXPENSE", [("Administrative Expenses", "EXPENSE", []), ("Selling Expenses", "EXPENSE", [])]),
            ("Depreciation", "EXPENSE", []), ("Interest", "EXPENSE", []), ("Taxes", "EXPENSE", []),
            ("Adjustments", "EXPENSE", []), ("Appropriations", "EXPENSE", []),
            ("Taxes on Purchases", "EXPENSE", []), ("TCS Expenses", "EXPENSE", []),
            ("GST Tax Expenses", "EXPENSE", [("CGST Expenses", "EXPENSE", []), ("IGST Expenses", "EXPENSE", []),
                                              ("SGST/UTGST Expenses", "EXPENSE", [])]),
        ]),
    ]),
])


def _walk(spec, out):
    name, allow, kids = spec
    out.append((name, allow))
    for k in kids:
        _walk(k, out)
    return out


ALL_GROUPS = _walk(SPEC, [])
ALLOWS = dict(ALL_GROUPS)


def groups_for_ledgers():
    """[(group name, Account.Group value)] for the 'Under group' box of the ledger form."""
    return [(n, a) for n, a in ALL_GROUPS if a and a != "PARTY"]


def valid_place(account_group, name) -> bool:
    return bool(name) and ALLOWS.get(name) == account_group


def default_place(a) -> str:
    """The group a ledger sits in when no group was chosen for it."""
    party = getattr(a, "party", None)
    if party is not None:
        return "Sundry Debtors" if party.kind == "CUSTOMER" else "Sundry Creditors"
    code = a.code or ""
    g = a.group
    if g == "EQUITY":
        return "Shareholders Funds"
    if g == "LOAN":
        return "Loans and Advances"
    if g == "MISC":
        return "Miscellaneous Expenditure"
    if g == "ASSET":
        if hasattr(a, "bank") or code == "BANK":
            return "Bank"
        if code == "CASH":
            return "Cash"
        if code.startswith("IN_"):
            return "GST Input Accounts"
        return "Fixed Assets"
    if g == "LIABILITY":
        return "Current Liabilities"
    if g == "INCOME":
        return "Sales" if code in ("SALES", "SALES_RETURN") else "Other Income"
    if code in ("PURCHASES", "PURCHASE_RETURN"):
        return "Purchases"
    return "Selling Expenses" if code in ("ROUND_OFF", "ADJUSTMENT") else "Administrative Expenses"


def place_of(a) -> str:
    chosen = getattr(a, "tree_group", "") or ""
    if chosen and valid_place(a.group, chosen) and getattr(a, "party", None) is None and not hasattr(a, "bank"):
        return chosen
    return default_place(a)


class Node:
    def __init__(self, name, kind="group", key=""):
        self.name, self.kind, self.key = name, kind, key
        self.kids = []
        self.bal = None          # signed balance (Dr positive); None = nothing to total
        self.edit = self.stmt = None
        self.adds = []           # [(label, url)] things that can be created inside this group
        self.sub = ""            # small grey text after the name (kind of ledger)
        self.code = ""
        self.pk_key = ""
        self.under = ""

    def total(self):
        if self.kind != "group":
            return self.bal
        t, seen = ZERO, False
        for k in self.kids:
            v = k.total()
            if v is not None:
                t += v
                seen = True
        self.bal = t if seen else None
        return self.bal

    @property
    def bal_txt(self):
        return "" if self.bal is None or self.bal == 0 else drcr(self.bal)

    @property
    def count(self):
        return sum(1 if k.kind != "group" else k.count for k in self.kids)


def _new_ledger_url(group, place, back):
    return f"{reverse('ledger_new')}?group={group}&tree={quote(place)}&next={quote(back)}"


def build(role="OWNER"):
    back = reverse("master_tree")
    can_edit = role != "VIEWER"
    today = localdate()
    _, balances, *_ = reports._balances(today)

    def make(spec, path=""):
        name, allow, kids = spec
        n = Node(name, "group", f"{path}/{name}")
        for k in kids:
            n.kids.append(make(k, n.key))
        if can_edit and allow and allow != "PARTY":
            n.adds.append(("+ New ledger here", _new_ledger_url(allow, name, back)))
        return n

    root = make(SPEC)
    by_name = {}

    def index(n):
        by_name[n.name] = n
        for k in n.kids:
            index(k)
    index(root)

    if can_edit:
        by_name["Sundry Debtors"].adds.append(("+ New customer", f"{reverse('party_new')}?next={quote(back)}"))
        by_name["Sundry Creditors"].adds.append(("+ New supplier", f"{reverse('party_new')}?t=creditors&next={quote(back)}"))
        by_name["Bank"].adds.append(("+ New bank account", f"{reverse('bank_new')}?next={quote(back)}"))

    def kind_text(a):
        if hasattr(a, "party"):
            return "party"
        if hasattr(a, "bank"):
            return "bank"
        return "system" if a.is_system else ""

    flat = []                                           # for the Name / Short Name tabs
    for a in Account.objects.select_related("party", "bank").order_by("name"):
        place = place_of(a)
        parent = by_name.get(place) or by_name["Administrative Expenses"]
        leaf = Node(a.name, "leaf", f"{parent.key}/#{a.pk}")
        leaf.bal, leaf.code, leaf.under, leaf.sub = balances.get(a.id, ZERO), a.code or "", place, kind_text(a)
        party, bank = getattr(a, "party", None), getattr(a, "bank", None)
        if party is not None:
            leaf.edit = reverse("party_edit", args=[party.pk]) + f"?next={quote(back)}"
            leaf.stmt = reverse("party_ledger", args=[party.pk])
        elif bank is not None:
            leaf.edit = reverse("bank_edit", args=[bank.pk]) + f"?next={quote(back)}"
            leaf.stmt = reverse("bank_book", args=[bank.pk])
        else:
            leaf.edit = reverse("ledger_edit", args=[a.pk]) + f"?next={quote(back)}"
            leaf.stmt = reverse("ledger_statement", args=[a.pk])
        parent.kids.append(leaf)
        flat.append(leaf)

    for g in by_name.values():                          # sub-groups first (in the standard order), then ledgers by name
        subs = [k for k in g.kids if k.kind == "group"]
        g.kids = subs + sorted((k for k in g.kids if k.kind != "group"), key=lambda k: k.name.lower())

    # stock: the closing value (entered on the Stock value page) and every item
    inv = by_name["Inventories"]
    stock = Node("Stock in Hand", "leaf", inv.key + "/#stock")
    stock.bal, stock.sub = reports.stock_at(today), "stock value"
    stock.edit = reverse("stock_value") if can_edit else None
    inv.kids.append(stock)
    items = Node("Stock Items", "group", inv.key + "/items")
    if can_edit:
        items.adds.append(("+ New item", reverse("item_new")))
    for it in Item.objects.order_by("name"):
        n = Node(it.name + (f" ({it.design_no})" if it.design_no else ""), "leaf", f"{items.key}/#{it.pk}")
        n.sub, n.edit = "item", reverse("item_variants", args=[it.pk])
        items.kids.append(n)
    inv.kids.append(items)

    root.total()
    for name in ("All Accounts", "Balance Sheet", "Profit and Loss"):
        by_name[name].bal = None                        # the top levels mix assets and income, so no single figure
    return {"root": root, "flat": flat}
