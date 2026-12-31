"""
Who may do what. Pure Python (no Django), so it is easy to test.

Roles (set per company, so one person can be Owner in one company and Sales in another):
  OWNER       everything, including adding and changing users
  ACCOUNTANT  everything except managing users
  SALES       bills, orders, parties, receiving payments, documents and viewing stock;
              no expenses, GST, reports, banking, bill cancellation or stock changes
  VIEWER      can look at everything (except users) but cannot change anything
"""
OWNER, ACCOUNTANT, SALES, VIEWER = "OWNER", "ACCOUNTANT", "SALES", "VIEWER"
ROLES = [(OWNER, "Owner (everything)"), (ACCOUNTANT, "Accountant (everything except users)"),
         (SALES, "Sales (bills, orders, payments received)"), (VIEWER, "Viewer (look only)")]

# which section each screen belongs to
SECTION_OF = {}


def _add(section, *names):
    for n in names:
        SECTION_OF[n] = section


_add("home", "dashboard")
_add("bills", "invoice_list", "invoice_new", "invoice_edit", "invoice_refs", "invoice_detail", "invoice_print", "invoice_post", "invoice_convert", "invoice_einvoice", "invoice_ewb")
_add("bill_cancel", "invoice_cancel", "invoice_delete", "invoice_irn_cancel", "invoice_ewb_cancel")
_add("parties", "party_list", "party_ledger")
_add("party_edit", "party_new", "party_edit", "gstin_check", "party_addresses", "party_address_action")
_add("payments", "payment_new", "payment_bills", "payment_list", "payment_cancel")
_add("orders", "order_list", "order_new", "order_pending", "order_detail", "order_bill",
     "order_to_sales_order", "order_to_delivery_note", "order_cancel", "order_close")
_add("documents", "document_list", "document_upload", "document_file")
_add("stock_view", "stock_list", "stock_item", "stock_variants", "item_list", "item_variants", "barcode_labels", "barcode_lookup")
_add("stock_edit", "stock_adjust", "stock_move_delete", "stock_toggle", "stock_rebuild", "stock_value", "item_new", "variant_add",
     "variant_bulk", "variant_barcodes", "variant_delete")
_add("expenses", "expense_list", "expense_new", "expense_head_add", "expense_cancel")
_add("gst", "gst_home", "report_gstr9", "gstr1_xlsx", "gstr1_json", "gstr3b", "gstr3b_xlsx", "gst_year", "gst_pay",
     "gst_pay_cancel", "gstr2b_list", "gstr2b_detail", "gstr2b_delete")
_add("reports", "reports_home", "report_profit_item", "report_profit_customer", "report_sales", "report_obc", "report_ageing", "report_hsn",
     "report_pl", "report_bs", "report_tb", "report_division", "report_outstanding_division", "report_cashflow")
_add("banking", "banking_home", "bank_new", "bank_edit", "cash_book", "bank_book", "bank_reconcile", "daybook",
     "contra_new", "pdc_list", "pdc_new", "pdc_detail", "pdc_action")
_add("vouchers", "voucher_list", "voucher_delete")
_add("accounts", "ledger_list", "ledger_new", "ledger_edit", "ledger_delete", "ledger_statement", "journal_new",
     "journal_edit", "journal_note", "voucher_print")
_add("masters", "master_tree")
_add("audit", "audit_log")
_add("pricelists", "pricelist_list", "pricelist_edit", "pricelist_toggle")
_add("reminders", "reminder_list", "message_send")
_add("salesmen", "salesman_list", "salesman_toggle", "report_salesman")
_add("year_end", "year_end")
_add("backup", "backup_home", "backup_download", "backup_now", "backup_restore", "backup_folder")
_add("import", "import_home", "import_sample", "import_run")
_add("divisions", "division_list", "division_toggle")
_add("users", "team_list", "team_add", "team_update", "team_remove", "company_new")
_add("open", "login", "logout", "company_switch")

ALL_SECTIONS = set(SECTION_OF.values())
GRANTS = {
    OWNER: ALL_SECTIONS,
    ACCOUNTANT: ALL_SECTIONS - {"users", "vouchers", "year_end", "backup", "audit"},
    SALES: {"home", "reminders", "bills", "parties", "party_edit", "payments", "orders", "documents", "stock_view", "open"},
    VIEWER: ALL_SECTIONS - {"users", "vouchers", "year_end", "backup", "import", "audit"},
}


def sections_for(role) -> set:
    return set(GRANTS.get(role, GRANTS[VIEWER]))


def allowed(role, url_name, method="GET") -> bool:
    """A screen we do not know about is treated like accounting work: owner and accountant only."""
    section = SECTION_OF.get(url_name, "unknown")
    if section == "open":
        return True
    if role == VIEWER:
        return method in ("GET", "HEAD") and section in GRANTS[VIEWER]
    if section == "unknown":
        return role in (OWNER, ACCOUNTANT)
    return section in sections_for(role)
