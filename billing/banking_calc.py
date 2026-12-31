"""Small pure helpers for banking. No Django."""
from datetime import date
from decimal import Decimal


def bank_balance(book_balance: Decimal, deposits_uncleared: Decimal, payments_uncleared: Decimal) -> Decimal:
    """
    The balance the bank statement should show.
      books    = bank + deposits the bank has not credited yet - cheques it has not paid yet
      so bank  = books - uncleared deposits + uncleared payments
    """
    return book_balance - deposits_uncleared + payments_uncleared


def cheque_state(cheque_date: date, today: date, status: str) -> str:
    """'due' (date reached, still pending), 'upcoming', or the final status in lower case."""
    if status != "PENDING":
        return status.lower()
    return "due" if cheque_date <= today else "upcoming"
