"""Bank payouts (base/banks.py). Run: python manage.py test base.test_banks

Default route: the gateway's bank-transfer event {account_number, bank_name}. The bank-paybill route
(account number as paybill account reference) needs gateway support and sits behind PESAWAY_BANK_VIA_PAYBILL.
"""
from django.test import TestCase, override_settings

from base.banks import BankRoutingError, resolve_bank_destination
from base.models import Bank
from base.services import ValidationError, _build_destination_from_payee, create_payee, seed_predefined_expense_categories
from eusers.models import User
from ledger.services import LedgerError, PesaWayPayoutRouter


def route(destination, recipient_type="BANK"):
    return PesaWayPayoutRouter(destination, recipient_type=recipient_type, mobile_channel_validator=lambda c: c).route()


class BankRoutingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        seed_predefined_expense_categories()
        Bank.objects.create(name="Test Bank", code="99", paybill_number="999999", paybill_verified=True, account_min_length=6, account_max_length=14)
        Bank.objects.create(name="Unverified Bank", code="98", paybill_number="888888", paybill_verified=False)
        Bank.objects.create(name="Closed Bank", code="97", active=False)
        cls.user = User.objects.create_user("254700000111", "pw12345678", full_name="Payer", account_type=User.AccountType.INDIVIDUAL)

    def test_resolves_code_to_bank_name_and_account_for_bank_transfer(self):
        d = resolve_bank_destination("99", "0123 4567-89")
        self.assertEqual(d, {"bank_name": "Test Bank", "bank_code": "99", "account_number": "0123456789"})
        # No verified paybill is needed on the bank-transfer route.
        self.assertEqual(resolve_bank_destination("98", "123456")["bank_name"], "Unverified Bank")

    def test_refuses_unknown_inactive_and_malformed(self):
        for code, acct, msg in (("77", "123456", "Unknown bank code"), ("97", "123456", "turned off"),
                                ("99", "123", "6–14 characters"), ("99", "12#456", "letters and digits"), ("99", "", "Enter the bank account")):
            with self.assertRaisesMessage(BankRoutingError, msg):
                resolve_bank_destination(code, acct)

    def test_bank_payee_needs_only_code_and_account(self):
        payee = create_payee(self.user, {"payee_type": "BANK", "label": "Landlord", "bank_code": "99", "account_number": "0123456789"})
        self.assertEqual((payee.bank_name, payee.bank_code), ("Test Bank", "99"))
        dest = _build_destination_from_payee(payee)
        self.assertEqual((dest["bank_name"], dest["account_number"]), ("Test Bank", "0123456789"))
        self.assertFalse(dest.get("paybill_number"))
        with self.assertRaisesMessage(ValidationError, "Unknown bank code"):
            create_payee(self.user, {"payee_type": "BANK", "label": "X", "bank_code": "77", "account_number": "0123456789"})

    def test_pesaway_sends_bank_payouts_through_the_bank_transfer_event(self):
        slug, payload = route(resolve_bank_destination("99", "0123456789"))
        self.assertEqual(slug, "bank-transfer")
        self.assertEqual(payload, {"account_number": "0123456789", "bank_name": "Test Bank", "reason": "QuickBills payout"})
        # Even a destination that still carries a paybill (saved while the paybill route was on) uses bank-transfer.
        slug, _ = route({"paybill_number": "999999", "account_reference": "0123456789", "account_number": "0123456789", "bank_name": "Test Bank"})
        self.assertEqual(slug, "bank-transfer")
        with self.assertRaises(LedgerError):
            route({"account_number": "0123456789"})
        # Ordinary paybill payouts keep their existing PesaWay payload unchanged.
        _, payload = route({"paybill_number": "888880", "account_reference": "54301928374"}, recipient_type="PAYBILL")
        self.assertNotIn("account_reference", payload)

    @override_settings(PESAWAY_BANK_VIA_PAYBILL=True)
    def test_paybill_route_when_enabled(self):
        d = resolve_bank_destination("99", "0123456789")
        self.assertEqual((d["paybill_number"], d["account_reference"]), ("999999", "0123456789"))
        with self.assertRaisesMessage(BankRoutingError, "hasn't been verified"):
            resolve_bank_destination("98", "123456")
        slug, payload = route(d)
        self.assertEqual(slug, "b2b")
        self.assertEqual(payload, {"account_number": "999999", "channel": "MPESA Paybill", "reason": "QuickBills payout", "account_reference": "0123456789"})
        with self.assertRaises(LedgerError):
            route({"paybill_number": "999999", "bank_name": "Test Bank"})
