from datetime import date, timedelta
from unittest.mock import patch

from django.core import mail
from django.test import TestCase, override_settings

from base.services import ValidationError, update_user_profile
from eusers.models import User
from ledger.models import Account, State, Transaction, TransactionType
from .scheduled import dispatch, greeting, previous_month
from .models import ScheduledEmail


@override_settings(ENV="production", EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class ScheduledTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(phone_number="254712345612", email="owner@example.org", full_name="Amina",
                                             account_type="INDIVIDUAL")

    @patch("notifications.scheduled.timezone.localdate", return_value=date(2027, 1, 1))
    def test_holiday_consent_and_deduplication(self, _):
        self.assertEqual(dispatch("holiday"), 0)
        with self.assertRaises(ValidationError):
            update_user_profile(self.user, {"holiday_emails": "false"})
        update_user_profile(self.user, {"holiday_emails": True})
        with override_settings(ENV="stage"):
            self.assertEqual(dispatch("holiday"), 0)
        self.assertEqual(dispatch("holiday"), 1)
        self.assertEqual(dispatch("holiday"), 0)
        self.assertEqual(mail.outbox[0].to, ["owner@example.org"])
        self.assertIn("Happy New Year", mail.outbox[0].subject)
        self.assertEqual(ScheduledEmail.objects.get().status, "accepted")
        update_user_profile(self.user, {"email": "other@example.org"})
        self.assertFalse(self.user.holiday_emails)

    def test_designs_and_non_holiday(self):
        self.assertIsNone(greeting(date(2027, 2, 3)))
        self.assertEqual(len({greeting(date(2027, m, d))[2] for m, d in [(1, 1), (6, 1), (12, 25), (12, 26)]}), 4)

    @patch("notifications.scheduled.timezone.localdate", return_value=date(2027, 1, 1))
    def test_monthly_scope_and_boundaries(self, _):
        update_user_profile(self.user, {"monthly_reviews": True})
        state, _ = State.objects.get_or_create(name="Active")
        kind = TransactionType.objects.create(name="TestCredit", state=state)
        account = Account.objects.create(account_number="test", user=self.user, owner_type="USER", state=state)
        other = Account.objects.create(account_number="other", owner_type="SYSTEM", state=state)
        start, end = previous_month(date(2027, 1, 1))
        for i, (owner, when, status) in enumerate([(account, start, "COMPLETED"), (account, end, "COMPLETED"),
                (account, start - timedelta(seconds=1), "COMPLETED"), (account, start, "FAILED"), (other, start, "COMPLETED")]):
            tx = Transaction.objects.create(account=owner, amount_minor=250050, currency="KES", state=state,
                transaction_type=kind, direction="PAY_IN", internal_reference=str(i), status=status)
            Transaction.objects.filter(pk=tx.pk).update(created_at=when)
        self.assertEqual(dispatch("monthly"), 1)
        self.assertEqual(dispatch("monthly"), 0)
        self.assertIn("December 2026", mail.outbox[0].subject)
        self.assertIn("Incoming (1): KES 2,500.50", mail.outbox[0].body)
