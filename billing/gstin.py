"""GSTIN checking: format, state code and the check character. Pure Python (no Django)."""
import re

_CHARS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
_PATTERN = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")


def checksum_char(first14: str) -> str:
    """The 15th character of a GSTIN, worked out from the first 14."""
    total = 0
    for i, ch in enumerate(first14):
        v = _CHARS.index(ch) * (1 if i % 2 == 0 else 2)
        total += v // 36 + v % 36
    return _CHARS[(36 - total % 36) % 36]


def error_for(gstin: str):
    """None if the GSTIN looks right, otherwise a short message saying what is wrong."""
    g = (gstin or "").strip().upper()
    if len(g) != 15:
        return "A GSTIN has 15 characters."
    if not _PATTERN.match(g):
        return "This is not in the format of a GSTIN (2 digits, 5 letters, 4 digits, 1 letter, then 3 more characters)."
    if checksum_char(g[:14]) != g[14]:
        return "The last character does not match the rest, so there is a typing mistake somewhere."
    return None


def state_code(gstin: str) -> str:
    return (gstin or "").strip().upper()[:2]


def pan(gstin: str) -> str:
    return (gstin or "").strip().upper()[2:12]
