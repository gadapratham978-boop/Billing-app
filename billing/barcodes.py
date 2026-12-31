"""
Barcodes for variants. Pure Python (no Django).

Labels use EAN-13, which every shop scanner reads. Numbers starting with 2 are reserved worldwide for a shop's
own use, so the codes made here can never clash with a manufacturer's barcode.
"""
_L = ["0001101", "0011001", "0010011", "0111101", "0100011", "0110001", "0101111", "0111011", "0110111", "0001011"]
_R = ["".join("1" if c == "0" else "0" for c in code) for code in _L]
_G = [code[::-1] for code in _R]
_PARITY = ["LLLLLL", "LLGLGG", "LLGGLG", "LLGGGL", "LGLLGG", "LGGLLG", "LGGGLL", "LGLGLG", "LGLGGL", "LGGLGL"]


def check_digit(first12: str) -> str:
    total = sum(int(d) * (3 if i % 2 else 1) for i, d in enumerate(first12))
    return str((10 - total % 10) % 10)


def is_ean13(code: str) -> bool:
    code = (code or "").strip()
    return len(code) == 13 and code.isdigit() and check_digit(code[:12]) == code[12]


def normalize(code: str):
    """A 12 digit code gets its check digit; a valid 13 digit code is kept; anything else is None."""
    code = (code or "").strip()
    if len(code) == 12 and code.isdigit():
        return code + check_digit(code)
    return code if is_ean13(code) else None


def for_number(n: int) -> str:
    """The shop's own barcode for variant number n: 2 + 11 digits + check digit."""
    if n < 0 or n >= 10 ** 11:
        raise ValueError("number out of range")
    first12 = "2" + f"{n:011d}"
    return first12 + check_digit(first12)


def modules(code: str) -> str:
    """The 95 black/white modules ('1' = bar) of an EAN-13 code."""
    if not is_ean13(code):
        raise ValueError("not a valid EAN-13 number")
    parity = _PARITY[int(code[0])]
    left = "".join((_L if p == "L" else _G)[int(d)] for p, d in zip(parity, code[1:7]))
    right = "".join(_R[int(d)] for d in code[7:])
    return "101" + left + "01010" + right + "101"


def svg(code: str, bar_width: float = 1.6, height: float = 60, caption: str = "") -> str:
    """An SVG picture of the barcode with the number printed under it (quiet zones included)."""
    m = modules(code)
    quiet = 11
    width = (len(m) + 2 * quiet) * bar_width
    parts = []
    i = 0
    while i < len(m):
        if m[i] == "1":
            j = i
            while j < len(m) and m[j] == "1":
                j += 1
            parts.append(f'<rect x="{(quiet + i) * bar_width:.2f}" y="0" width="{(j - i) * bar_width:.2f}" height="{height}"/>')
            i = j
        else:
            i += 1
    text_y = height + 12
    digits = (f'<text x="{(quiet - 8) * bar_width:.2f}" y="{text_y}" font-size="11">{code[0]}</text>'
              f'<text x="{(quiet + 3) * bar_width:.2f}" y="{text_y}" font-size="11" textLength="{42 * bar_width:.2f}">{code[1:7]}</text>'
              f'<text x="{(quiet + 50) * bar_width:.2f}" y="{text_y}" font-size="11" textLength="{42 * bar_width:.2f}">{code[7:]}</text>')
    extra = f'<text x="2" y="{text_y + 14}" font-size="10">{caption}</text>' if caption else ""
    total_h = height + (28 if caption else 16)
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{width:.0f}" height="{total_h}" viewBox="0 0 {width:.2f} {total_h}" '
            f'font-family="monospace" fill="#000">{"".join(parts)}{digits}{extra}</svg>')
