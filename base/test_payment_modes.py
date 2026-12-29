"""'Pay from wallet' debits the wallet only; 'STK push' asks the payer's phone for the money first."""
import json

from django.test import Client, TestCase
from django.test.utils import override_settings

from ledger.models import PaymentRequest

from .models import PaymentBatch


@override_settings(PAYMENT_MICROSERVICE_URL="", PAYMENT_MICROSERVICE_SANDBOX=True)
class PaymentModeTests(TestCase):
    def setUp(self):
        self.client = Client()
        self._n = 0
        self.token = self._post("/api/v1/auth/register/", {
            "phone_number": "254700000123", "password": "StrongPass123!",
            "full_name": "Mode Tester", "account_type": "INDIVIDUAL",
        }).json()["token"]
        self.payee_id = self._post("/api/v1/payees/", {
            "label": "KPLC", "payee_type": "PAYBILL", "paybill_number": "888880",
            "account_reference": "ACC-1", "expense_category": "utilities",
        }).json()["payee"]["id"]

    def _post(self, path, payload):
        headers = {}
        if getattr(self, "token", None):
            self._n += 1
            headers = {"HTTP_AUTHORIZATION": f"Bearer {self.token}", "HTTP_IDEMPOTENCY_KEY": f"mode-{self._n}"}
        return self.client.post(path, data=json.dumps(payload), content_type="application/json", **headers)

    def _balance(self):
        wallets = self.client.get("/api/v1/wallets/", HTTP_AUTHORIZATION=f"Bearer {self.token}").json()["wallets"]
        return next(w for w in wallets if w["wallet_type"] == "PRIMARY")["available_balance_minor"]

    def _stk_count(self):
        return PaymentRequest.objects.filter(operation=PaymentRequest.Operation.STK_PUSH).count()

    def _pay(self, mode, amount):
        return self._post("/api/v1/payments/quick-pay/", {"payee_id": self.payee_id, "amount_minor": amount, "payment_mode": mode})

    def test_wallet_payment_debits_the_wallet(self):
        self._post("/api/v1/wallets/topups/", {"amount_minor": 1000, "simulate": True})
        before, stk_before = self._balance(), self._stk_count()
        response = self._pay("WALLET", 500)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["batch"]["status"], "SUCCEEDED")
        self.assertEqual(before - self._balance(), 510)  # amount + 2% fee
        self.assertEqual(self._stk_count(), stk_before)  # no M-Pesa prompt for a wallet payment

    def test_wallet_payment_with_short_balance_is_refused_without_stk(self):
        self._post("/api/v1/wallets/topups/", {"amount_minor": 100, "simulate": True})
        before, stk_before = self._balance(), self._stk_count()
        response = self._pay("WALLET", 500)
        self.assertEqual(response.status_code, 400)
        self.assertIn("pay with STK push", json.dumps(response.json()))
        self.assertEqual(self._balance(), before)
        self.assertFalse(PaymentBatch.objects.exists())
        self.assertEqual(self._stk_count(), stk_before)

    def test_stk_payment_requests_an_stk_push_for_the_total(self):
        stk_before = self._stk_count()
        response = self._pay("STK", 500)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._stk_count(), stk_before + 1)
        batch = PaymentBatch.objects.get(id=response.json()["batch"]["id"])
        self.assertEqual(batch.payment_mode, "STK")
        self.assertEqual(batch.metadata.get("collection_phone_number"), "254700000123")
        self.assertEqual(float(batch.metadata.get("collection_amount_minor")), 510.0)
