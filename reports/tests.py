from datetime import date, datetime, time
from decimal import Decimal

from django.core import mail
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from eusers.models import AccessToken, User
from ledger.models import Account, Transaction
from ledger.services import (
    complete_pay_in,
    complete_payout,
    fail_transaction,
    get_or_create_user_account,
    initiate_pay_in,
    initiate_payout,
)

from .statements import (
    build_wallet_statement,
    generate_wallet_statement,
    read_verification_token,
    safe_slug,
    statement_file_name,
)


def _at(day, hour=10):
    return timezone.make_aware(datetime.combine(day, time(hour, 0)), timezone.get_current_timezone())


class StatementNamingTests(SimpleTestCase):
    def test_slug_is_ascii_hyphenated_and_safe(self):
        self.assertEqual(safe_slug("Wanjiru Kamau-Njoroge & Co."), "Wanjiru-Kamau-Njoroge-Co")
        self.assertEqual(safe_slug("Zoë Müller / Ndéyé"), "Zoe-Muller-Ndeye")
        self.assertEqual(safe_slug('../../etc/passwd"'), "etc-passwd")
        self.assertEqual(safe_slug("  "), "Customer")

    def test_statement_file_name_pattern(self):
        self.assertEqual(
            statement_file_name("Stephen Osiru", date(2026, 12, 1), date(2026, 12, 29)),
            "QuickBills_Statement_Stephen-Osiru_01Dec2026-29Dec2026.pdf",
        )


class WalletStatementArithmeticTests(TestCase):
    """Opening balance + paid in - withdrawn = closing, and every row's balance follows from the one before."""

    def setUp(self):
        self.user = User.objects.create_user("254700100200", "Pass@1234", full_name="Amina Otieno", account_type="INDIVIDUAL", email="amina@example.com")
        self.wallet = get_or_create_user_account(self.user)
        self.vault = get_or_create_user_account(self.user, account_kind=Account.AccountKind.VAULT)
        other = User.objects.create_user("254700100201", "Pass@1234", full_name="Other Person", account_type="INDIVIDUAL")
        self.other_wallet = get_or_create_user_account(other)

    def _pay_in(self, account, amount, day, complete=True, reference=None):
        tx = initiate_pay_in(account, amount_minor=Decimal(amount), reference=reference or "", description="M-Pesa top-up")
        if complete:
            tx = complete_pay_in(tx, receipt=f"R{Transaction.objects.count():08d}")
        Transaction.objects.filter(pk=tx.pk).update(created_at=_at(day), processed_at=_at(day) if complete else None)
        return tx

    def _pay_out(self, account, amount, day, outcome="complete", metadata=None, description="December bills — Home fibre"):
        tx = initiate_payout(account, amount_minor=Decimal(amount), description=description, metadata=metadata)
        if outcome == "complete":
            tx = complete_payout(tx, receipt=f"P{Transaction.objects.count():08d}")
        elif outcome == "fail":
            tx = fail_transaction(tx, reason="Declined")
        Transaction.objects.filter(pk=tx.pk).update(created_at=_at(day), processed_at=_at(day) if outcome != "pending" else None)
        return tx

    def _seed(self):
        # Before the period: +3,000.00 then -500.00 -> opening 2,500.00
        self._pay_in(self.wallet, 300000, date(2026, 11, 20))
        self._pay_out(self.wallet, 50000, date(2026, 11, 25))
        # In the period
        self._pay_in(self.wallet, 1200000, date(2026, 12, 2))
        self._pay_out(self.wallet, 418200, date(2026, 12, 6))
        self._pay_out(self.wallet, 102000, date(2026, 12, 7), metadata={"fee_amount_minor": 2000, "batch_id": "b-1"})
        self._pay_out(self.wallet, 326400, date(2026, 12, 8), outcome="fail")
        self._pay_out(self.wallet, 10000, date(2026, 12, 9), outcome="pending")
        self._pay_in(self.wallet, 3000000, date(2026, 12, 16))
        # Noise that must never reach this statement: after the period, other wallets, other users
        self._pay_in(self.wallet, 99900, date(2027, 1, 3))
        self._pay_in(self.vault, 777700, date(2026, 12, 10))
        self._pay_in(self.other_wallet, 5000000, date(2026, 12, 10))

    def test_opening_plus_credits_minus_debits_equals_closing(self):
        self._seed()
        statement = build_wallet_statement(self.wallet, "Amina Otieno", date(2026, 12, 1), date(2026, 12, 31))

        self.assertEqual(statement.opening_minor, Decimal("250000"))
        self.assertEqual(statement.paid_in_minor, Decimal("4200000"))
        self.assertEqual(statement.withdrawn_minor, Decimal("418200") + Decimal("102000"))
        self.assertEqual(statement.closing_minor, statement.opening_minor + statement.paid_in_minor - statement.withdrawn_minor)
        self.assertEqual(statement.closing_minor, Decimal("3929800"))
        # Only this wallet's rows, oldest first; the fee is its own row.
        self.assertEqual(len(statement.rows), 7)
        self.assertEqual([row.completed_at.date() for row in statement.rows], sorted(row.completed_at.date() for row in statement.rows))
        self.assertEqual(statement.categories["Transaction fees"], [Decimal("0"), Decimal("2000")])
        self.assertEqual(statement.categories["M-PESA top-ups"][0], Decimal("4200000"))

    def test_each_row_balance_follows_the_previous_row(self):
        self._seed()
        statement = build_wallet_statement(self.wallet, "Amina Otieno", date(2026, 12, 1), date(2026, 12, 31))

        balance = statement.opening_minor
        for row in statement.rows:
            if row.applied:
                balance = balance + row.paid_in - row.withdrawn
            else:  # failed / pending rows are listed with no amounts and no effect
                self.assertEqual((row.paid_in, row.withdrawn), (Decimal("0"), Decimal("0")))
            self.assertEqual(row.balance, balance, row.details)
        self.assertEqual(statement.rows[-1].balance, statement.closing_minor)
        self.assertEqual({row.status for row in statement.rows if not row.applied}, {"Failed", "Pending"})

    def test_top_up_increases_the_running_balance(self):
        self._seed()
        statement = build_wallet_statement(self.wallet, "Amina Otieno", date(2026, 12, 1), date(2026, 12, 31))
        top_up = statement.rows[0]
        self.assertEqual(top_up.paid_in, Decimal("1200000"))
        self.assertEqual(top_up.balance, statement.opening_minor + Decimal("1200000"))

    def test_full_history_closing_matches_the_wallet_balance(self):
        self._seed()
        self.wallet.refresh_from_db()
        statement = build_wallet_statement(self.wallet, "Amina Otieno", date(2026, 1, 1), date(2027, 1, 31))
        self.assertEqual(statement.opening_minor, Decimal("0"))
        # available excludes the pending 100.00 payout's reservation; the statement counts completed money only
        self.assertEqual(statement.closing_minor, self.wallet.available_balance_minor + self.wallet.reserved_balance_minor)

    def test_pdf_is_branded_named_and_verifiable(self):
        self._seed()
        pdf, file_name, statement, reference = generate_wallet_statement(self.user, None, {"date_from": "2026-12-01", "date_to": "2026-12-31"})

        self.assertTrue(pdf.startswith(b"%PDF"))
        self.assertEqual(file_name, "QuickBills_Statement_Amina-Otieno_01Dec2026-31Dec2026.pdf")
        self.assertIn(b"Inter-Regular", pdf)  # embedded Unicode font, so "—" is not printed as "?"
        self.assertIn(b"/Subtype /Image", pdf)  # logo
        self.assertIn(b"QuickBills Wallet Statement", pdf)  # PDF metadata title
        self.assertNotIn(b"STATEMENT VERIFIED", pdf)
        self.assertNotIn(b"0 0.64 0.52", pdf)  # old teal

    @override_settings(EMAIL_LOGO_URL="https://api-quickbills.tanzira.co.ke/static/notifications/quickbills-logo-email.png")
    def test_statement_email_has_branded_html_and_pdf(self):
        self._seed()
        token = AccessToken.issue(self.user)[1]
        response = Client().post(
            "/api/v1/reports/transactions.statement.email/",
            data={"email": "amina@example.com", "date_from": "2026-12-01", "date_to": "2026-12-31", "transaction_kind": "statement"},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.body, "Attached is the QuickBills transaction statement you requested.")
        self.assertEqual(message.attachments[0][2], "application/pdf")
        html, mimetype = message.alternatives[0]
        self.assertEqual(mimetype, "text/html")
        self.assertIn('<img src="https://api-quickbills.tanzira.co.ke/static/notifications/quickbills-logo-email.png"', html)
        self.assertIn("Amina Otieno", html)

    def test_statement_endpoint_and_verification(self):
        self._seed()
        client = Client()
        token = AccessToken.issue(self.user)[1]
        response = client.get(
            "/api/v1/reports/transactions.statement.pdf",
            {"date_from": "2026-12-01", "date_to": "2026-12-31", "transaction_kind": "statement"},
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertEqual(response["Content-Disposition"], 'attachment; filename="QuickBills_Statement_Amina-Otieno_01Dec2026-31Dec2026.pdf"')

        _pdf, _name, statement, reference = generate_wallet_statement(self.user, None, {"date_from": "2026-12-01", "date_to": "2026-12-31"})
        from .statements import verification_token

        token = verification_token(statement, reference, timezone.localtime())
        facts = read_verification_token(token)
        self.assertEqual(facts["r"], reference)
        self.assertEqual(facts["c"], "39,298.00")
        ok = client.get("/api/v1/statements/verify/", {"t": token})
        self.assertEqual(ok.status_code, 200)
        self.assertContains(ok, reference)
        tampered = client.get("/api/v1/statements/verify/", {"t": token[:-2] + ("AA" if not token.endswith("AA") else "BB")})
        self.assertEqual(tampered.status_code, 404)
        self.assertEqual(client.get("/api/v1/statements/verify/", {"t": token, "format": "json"}).json()["statement"]["o"], "2,500.00")

    def test_reversed_dates_are_rejected(self):
        response = Client().get(
            "/api/v1/reports/transactions.statement.pdf",
            {"date_from": "2026-12-31", "date_to": "2026-12-01"},
            HTTP_AUTHORIZATION=f"Bearer {AccessToken.issue(self.user)[1]}",
        )
        self.assertEqual(response.status_code, 400)
