"""Pure helpers: GST state list, Indian number formatting, amount in words."""
from decimal import Decimal, ROUND_HALF_UP

STATES = [
    ("01", "Jammu & Kashmir"), ("02", "Himachal Pradesh"), ("03", "Punjab"),
    ("04", "Chandigarh"), ("05", "Uttarakhand"), ("06", "Haryana"), ("07", "Delhi"),
    ("08", "Rajasthan"), ("09", "Uttar Pradesh"), ("10", "Bihar"), ("11", "Sikkim"),
    ("12", "Arunachal Pradesh"), ("13", "Nagaland"), ("14", "Manipur"), ("15", "Mizoram"),
    ("16", "Tripura"), ("17", "Meghalaya"), ("18", "Assam"), ("19", "West Bengal"),
    ("20", "Jharkhand"), ("21", "Odisha"), ("22", "Chhattisgarh"), ("23", "Madhya Pradesh"),
    ("24", "Gujarat"), ("26", "Dadra & Nagar Haveli and Daman & Diu"), ("27", "Maharashtra"),
    ("29", "Karnataka"), ("30", "Goa"), ("31", "Lakshadweep"), ("32", "Kerala"),
    ("33", "Tamil Nadu"), ("34", "Puducherry"), ("35", "Andaman & Nicobar Islands"),
    ("36", "Telangana"), ("37", "Andhra Pradesh"), ("38", "Ladakh"), ("97", "Other Territory"),
]


def inr(value) -> str:
    """1234567.5 -> '12,34,567.50' (Indian digit grouping: thousands, lakhs, crores)."""
    try:
        d = Decimal(value)
    except Exception:
        return str(value)
    neg = d < 0
    whole, frac = f"{abs(d).quantize(Decimal('0.01'), ROUND_HALF_UP):.2f}".split(".")
    if len(whole) > 3:
        head, tail, groups = whole[:-3], whole[-3:], []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        whole = ",".join(groups + [tail])
    return f"{'-' if neg else ''}{whole}.{frac}"


def drcr(value) -> str:
    d = Decimal(value)
    if d == 0:
        return "0.00"
    return f"{inr(abs(d))} {'Dr' if d > 0 else 'Cr'}"


_ONES = ["", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine", "Ten",
         "Eleven", "Twelve", "Thirteen", "Fourteen", "Fifteen", "Sixteen", "Seventeen",
         "Eighteen", "Nineteen"]
_TENS = ["", "", "Twenty", "Thirty", "Forty", "Fifty", "Sixty", "Seventy", "Eighty", "Ninety"]


def _two(n):
    if n < 20:
        return _ONES[n]
    return _TENS[n // 10] + (" " + _ONES[n % 10] if n % 10 else "")


def _three(n):
    h, r = divmod(n, 100)
    parts = []
    if h:
        parts.append(_ONES[h] + " Hundred")
    if r:
        parts.append(_two(r))
    return " ".join(parts)


def _int_words(n):
    if n == 0:
        return "Zero"
    crore, n = divmod(n, 10 ** 7)
    lakh, n = divmod(n, 10 ** 5)
    thousand, n = divmod(n, 1000)
    parts = []
    if crore:
        parts.append(_int_words(crore) + " Crore")
    if lakh:
        parts.append(_two(lakh) + " Lakh")
    if thousand:
        parts.append(_two(thousand) + " Thousand")
    if n:
        parts.append(_three(n))
    return " ".join(parts)


def amount_in_words(amount) -> str:
    d = Decimal(amount).quantize(Decimal("0.01"), ROUND_HALF_UP)
    rupees = int(d)
    paise = int((d - rupees) * 100)
    words = "Rupees " + _int_words(rupees)
    if paise:
        words += " and " + _two(paise) + " Paise"
    return words + " Only"


# Printed under "Terms & Conditions" on every bill. Edit the wording here.
INVOICE_TERMS = [
    "Goods once sold cannot be taken back or exchanged and dispatched on buyers risk.",
    "Interest @24%p.a. will be charged for payment received after due date.",
    "No complain will be accepted unless notified within a week after goods received.",
    "Rights to collecting amount against GST invoice at any moment reserved.",
]
