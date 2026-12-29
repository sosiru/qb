"""
Bank payouts: the user picks the bank (its CBK code, e.g. "01" for KCB) and types the account number;
resolve_bank_destination() looks the bank up in the Bank table.

Default route — the payment gateway's bank-transfer event, which takes {account_number, bank_name}.
Paybill route (settings.PESAWAY_BANK_VIA_PAYBILL, default OFF) — the bank's M-PESA paybill with the
account number as the account reference. It stays off because the gateway's PesaWay B2B paybill payload has
no account-reference field, so the reference would be dropped and the bank couldn't credit the customer.
Turn it on only once the gateway supports a paybill account reference. On that route banks without a
verified paybill are refused, so money is never sent to a guessed number.
"""
import re

from django.conf import settings

from .models import Bank


class BankRoutingError(ValueError):
    """Raised when a bank code / account number can't be routed; the message is user-facing."""


def normalize_bank_code(code):
    code = str(code or "").strip()
    return code.zfill(2) if code.isdigit() and len(code) < 2 else code


def find_bank(code):
    code = normalize_bank_code(code)
    return Bank.objects.filter(code=code).first() if code else None


def bank_via_paybill():
    return bool(getattr(settings, "PESAWAY_BANK_VIA_PAYBILL", False))


def bank_available(bank):
    """Can this bank be paid on the active route?"""
    return bool(bank.routable if bank_via_paybill() else bank.active)


def resolve_bank_destination(bank_code, account_number):
    """Return {bank_name, bank_code, account_number} (bank-transfer route), plus {paybill_number,
    account_reference} on the paybill route, or raise BankRoutingError."""
    bank = find_bank(bank_code)
    if not bank:
        raise BankRoutingError(f"Unknown bank code “{bank_code}”. Pick a bank from the list.")
    if not bank.active:
        raise BankRoutingError(f"Payouts to {bank.name} are turned off.")
    via_paybill = bank_via_paybill()
    if via_paybill and not (bank.paybill_number and bank.paybill_verified):
        raise BankRoutingError(f"Payouts to {bank.name} aren't available yet — its M-PESA paybill hasn't been verified.")
    account = re.sub(r"[\s-]", "", str(account_number or ""))
    if not account:
        raise BankRoutingError("Enter the bank account number.")
    if not re.fullmatch(r"[A-Za-z0-9]+", account):
        raise BankRoutingError("Bank account numbers can only contain letters and digits.")
    if bank.account_min_length and len(account) < bank.account_min_length or bank.account_max_length and len(account) > bank.account_max_length:
        span = f"{bank.account_min_length}–{bank.account_max_length}" if bank.account_min_length != bank.account_max_length else str(bank.account_min_length)
        raise BankRoutingError(f"{bank.name} account numbers are {span} characters long.")
    # bank.name is what the gateway's bank-transfer event receives as bank_name.
    destination = {"bank_name": bank.name, "bank_code": bank.code, "account_number": account}
    if via_paybill:
        destination.update(paybill_number=bank.paybill_number, account_reference=account)
    return destination
