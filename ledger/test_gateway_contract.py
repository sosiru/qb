"""Payment gateway + Notification Bus contract tests (HTTP mocked; nothing leaves the process).

Run: python manage.py test ledger.test_gateway_contract
"""
import hashlib
import hmac
import json
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from eusers.models import User
from notifications.models import NotificationEvent
from notifications.services import NotificationInterface, process_notification_event

from .models import PaymentRequest, Transaction
from .services import (
    PaymentService,
    complete_pay_in,
    gateway_base_url,
    get_or_create_user_account,
    initiate_pay_in,
)

CORE = "https://stage-payment.tanzira.co.ke/api/v1/core"
FORBIDDEN_TRANSFER_FIELDS = {"provider", "provider_account", "provider_slug", "recipient_type", "payment_method_type", "currency"}


class FakeResponse:
    def __init__(self, status_code=200, body=None, headers=None, text=None):
        self.status_code = status_code
        self._body = body
        self.headers = headers or {}
        self.text = text if text is not None else (json.dumps(body) if body is not None else "")

    def json(self):
        if self._body is None:
            raise ValueError("no JSON")
        return self._body


def envelope(data, status_code=200, message="ok"):
    return FakeResponse(status_code, {"success": True, "message": message, "data": data, "error": None})


def gateway_error(status_code, error, headers=None):
    return FakeResponse(status_code, {"success": False, "message": "Request failed", "data": None, "error": error}, headers)


@override_settings(PESAWAY_SYSTEM_SLUG="qb", PESAWAY_COLLECTION_EVENT_SLUG="load-wallet", PESAWAY_B2C_EVENT_SLUG="b2c",
                   PESAWAY_BANK_EVENT_SLUG="bank-transfer", PESAWAY_BANK_VIA_PAYBILL=False)
class PaymentGatewayContractTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(phone_number="254700900111", full_name="Gateway User",
                                             account_type=User.AccountType.INDIVIDUAL, password="test-pass")
        self.account = get_or_create_user_account(self.user)
        self.service = PaymentService(sandbox=False, base_url=CORE, api_key="system-key")

    def fund(self, amount_minor=500000):
        complete_pay_in(initiate_pay_in(self.account, amount_minor=amount_minor, reference=f"FUND-{amount_minor}"))

    def payout(self, destination=None, amount_minor=100000):
        return self.service.initiate_payout(self.account, amount_minor=amount_minor,
                                            destination=destination or {"phone_number": "254711000111", "channel": "MPESA"})

    def make_stale(self, payment_request):
        PaymentRequest.objects.filter(id=payment_request.id).update(created_at=timezone.now() - timezone.timedelta(minutes=6))

    # ------------------------------------------------------------------ base URL
    def test_bare_host_resolves_to_core_api_and_explicit_paths_are_kept(self):
        self.assertEqual(gateway_base_url("https://payment.tanzira.co.ke/"), "https://payment.tanzira.co.ke/api/v1/core")
        self.assertEqual(gateway_base_url(CORE + "/"), CORE)
        self.assertEqual(gateway_base_url(""), "")
        with self.settings(PAYMENT_MICROSERVICE_URL="https://stage-payment.tanzira.co.ke"):
            self.assertEqual(PaymentService(sandbox=False).base_url, CORE)

    # ------------------------------------------------------------------ inbound
    def test_inbound_initiate_request_shape_and_envelope_parsing(self):
        data = {"inbound_payment_id": "IN-1", "status": "INITIATED", "amount": "250.00", "currency": "KES", "next_action": None}
        with patch("ledger.services.requests.request", return_value=envelope(data)) as request:
            pr = self.service.initiate_stk_push(self.account, amount_minor=25000, phone_number="254711000111")
        method, url = request.call_args.args
        kwargs = request.call_args.kwargs
        self.assertEqual(method, "POST")
        self.assertEqual(url, f"{CORE}/inbound-payments/qb/load-wallet/initiate/")
        self.assertEqual(kwargs["headers"]["X-Api-Key"], "system-key")
        body = kwargs["json"]
        self.assertEqual(body["amount"], "250.00")
        self.assertEqual(body["external_reference"], pr.originator_ref)
        self.assertTrue(body["idempotency_key"])
        self.assertEqual(body["provider_payload"]["phone_number"], "254711000111")
        self.assertEqual(body["provider_payload"]["channel"], "MPESA")
        # 200 = queued, not paid.
        self.assertEqual(pr.request_id, "IN-1")
        self.assertEqual(pr.status, PaymentRequest.Status.PROCESSING)

    def test_inbound_status_query_uses_inbound_payments_path_and_settled_completes(self):
        with patch("ledger.services.requests.request", return_value=envelope({"inbound_payment_id": "IN-2", "status": "INITIATED"})):
            pr = self.service.initiate_stk_push(self.account, amount_minor=10000, phone_number="254711000111")
        status = {"inbound_payment_id": "IN-2", "status": "SETTLED", "amount": "100.00", "currency": "KES",
                  "external_reference": pr.originator_ref}
        with patch("ledger.services.requests.request", return_value=envelope(status)) as request:
            self.service.query_status(pr)
        self.assertEqual(request.call_args.args, ("GET", f"{CORE}/inbound-payments/IN-2/status/"))
        pr.refresh_from_db()
        self.assertEqual(pr.status, PaymentRequest.Status.COMPLETED)

    def test_inbound_broker_down_ends_the_attempt_so_a_retry_uses_a_new_key(self):
        with patch("ledger.services.requests.request", return_value=gateway_error(500, "[Errno 111] Connection refused")):
            pr = self.service.initiate_stk_push(self.account, amount_minor=10000, phone_number="254711000111")
        self.assertEqual(pr.status, PaymentRequest.Status.FAILED)
        self.assertIn("no M-PESA prompt was sent", pr.last_error)
        with patch("ledger.services.requests.request", return_value=envelope({"inbound_payment_id": "IN-3", "status": "INITIATED"})) as request:
            retry = self.service.initiate_stk_push(self.account, amount_minor=10000, phone_number="254711000111")
        self.assertNotEqual(request.call_args.kwargs["json"]["idempotency_key"], pr.request_payload["provider_payload"]["idempotency_key"])
        self.assertEqual(retry.request_id, "IN-3")

    # ------------------------------------------------------------------ outbound
    def test_outbound_initiate_request_shape_and_202_envelope(self):
        self.fund()
        data = {"outbound_transfer_id": "OUT-1", "outbound_transfer_event": "b2c", "status": "QUEUED", "amount": "1000.00", "currency": "KES"}
        with patch("ledger.services.requests.request", return_value=envelope(data, status_code=202)) as request:
            pr = self.payout()
        method, url = request.call_args.args
        body = request.call_args.kwargs["json"]
        self.assertEqual((method, url), ("POST", f"{CORE}/outbound-transfers/qb/b2c/initiate/"))
        self.assertEqual(body["amount"], "1000.00")
        self.assertTrue(body["idempotency_key"])
        self.assertEqual(body["external_reference"], pr.originator_ref)
        self.assertEqual(body["provider_payload"], {"phone_number": "254711000111", "channel": "MPESA", "reason": "QuickBills payout"})
        self.assertFalse(FORBIDDEN_TRANSFER_FIELDS & set(body))
        self.assertEqual(pr.request_id, "OUT-1")
        self.assertEqual(pr.status, PaymentRequest.Status.PROCESSING)

    def test_bank_payout_uses_bank_transfer_event(self):
        self.fund()
        with patch("ledger.services.requests.request", return_value=envelope({"outbound_transfer_id": "OUT-B", "status": "QUEUED"}, 202)) as request:
            self.payout({"type": "BANK", "account_number": "0123456789", "bank_name": "Test Bank", "bank_code": "99"})
        self.assertEqual(request.call_args.args[1], f"{CORE}/outbound-transfers/qb/bank-transfer/initiate/")
        self.assertEqual(request.call_args.kwargs["json"]["provider_payload"],
                         {"account_number": "0123456789", "bank_name": "Test Bank", "reason": "QuickBills payout"})

    def test_rate_limited_payout_is_retried_with_the_same_idempotency_key(self):
        self.fund()
        with patch("ledger.services.requests.request", return_value=gateway_error(429, "Too many requests", {"Retry-After": "30"})):
            with self.assertRaisesMessage(Exception, "retry after 30 seconds"):
                self.payout()
        pr = PaymentRequest.objects.get(operation=PaymentRequest.Operation.PAYOUT)
        self.assertEqual((pr.status, pr.request_id), (PaymentRequest.Status.PROCESSING, ""))
        self.make_stale(pr)
        with patch("ledger.services.requests.request", return_value=envelope({"outbound_transfer_id": "OUT-R", "status": "QUEUED"}, 202)) as request:
            self.service.retry_stale_processing()
        request.assert_called_once()
        self.assertEqual(request.call_args.kwargs["json"]["idempotency_key"], pr.request_payload["provider_payload"]["idempotency_key"])
        pr.refresh_from_db()
        self.assertEqual(pr.request_id, "OUT-R")

    def test_broker_down_on_transfer_flags_manual_review_and_is_never_resent(self):
        self.fund()
        with patch("ledger.services.requests.request", return_value=gateway_error(500, "[Errno 111] Connection refused")):
            pr = self.payout()
        self.assertEqual(pr.status, PaymentRequest.Status.PROCESSING)
        self.assertTrue(pr.request_payload["manual_review"])
        self.assertIn("manual review", pr.last_error)
        self.make_stale(pr)
        with patch("ledger.services.requests.request") as request:
            self.service.retry_stale_processing()
            self.service._submit_payment_request(pr)
        request.assert_not_called()
        self.account.refresh_from_db()
        self.assertEqual(self.account.reserved_balance_minor, 100000)  # funds stay reserved until a human decides

    def test_manual_review_status_is_not_resent_or_auto_failed(self):
        self.fund()
        with patch("ledger.services.requests.request", return_value=envelope({"outbound_transfer_id": "OUT-M", "status": "QUEUED"}, 202)):
            pr = self.payout()
        self.service.handle_webhook({"event": "outbound_transfer.manual_review", "outbound_transfer_id": "OUT-M", "status": "MANUAL_REVIEW",
                                     "external_reference": pr.originator_ref, "amount": "1000.00", "currency": "KES"})
        pr.refresh_from_db()
        self.assertEqual(pr.status, PaymentRequest.Status.PROCESSING)
        self.assertTrue(pr.request_payload["manual_review"])
        self.make_stale(pr)
        with patch("ledger.services.requests.request") as request:
            for _ in range(6):
                self.service.retry_stale_processing()
        request.assert_not_called()
        pr.refresh_from_db()
        self.assertEqual(pr.status, PaymentRequest.Status.PROCESSING)
        self.assertEqual(pr.transaction.status, Transaction.Status.PROCESSING)

    def test_transfer_status_query_and_final_statuses(self):
        self.fund()
        with patch("ledger.services.requests.request", return_value=envelope({"outbound_transfer_id": "OUT-S", "status": "QUEUED"}, 202)):
            pr = self.payout()
        status = {"outbound_transfer_id": "OUT-S", "status": "SUCCESS", "amount": "1000.00", "currency": "KES",
                  "external_reference": pr.originator_ref, "provider_transaction_id": "MPESA-XYZ"}
        with patch("ledger.services.requests.request", return_value=envelope(status)) as request:
            self.service.query_status(pr)
        self.assertEqual(request.call_args.args, ("GET", f"{CORE}/outbound-transfers/OUT-S/status/"))
        pr.refresh_from_db()
        self.assertEqual(pr.status, PaymentRequest.Status.COMPLETED)
        self.assertEqual(pr.transaction.transaction_receipt, "MPESA-XYZ")

    def test_error_text_comes_from_envelope_error_then_message(self):
        with patch("ledger.services.requests.request", return_value=gateway_error(400, "amount must be greater than zero")):
            with self.assertRaisesMessage(Exception, "amount must be greater than zero"):
                self.service._post("/outbound-transfers/qb/b2c/initiate/", {})
        with patch("ledger.services.requests.request", return_value=FakeResponse(404, None, text="<html>Not found</html>")):
            with self.assertRaisesMessage(Exception, "HTTP 404"):
                self.service._get("/nope/")

    # ------------------------------------------------------------------ webhooks
    def signed_post(self, payload, secret="whsec", signature=None):
        raw = json.dumps(payload).encode()
        signature = signature if signature is not None else hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        return self.client.post("/api/v1/payments/webhook/", data=raw, content_type="application/json",
                                HTTP_X_WEBHOOK_SIGNATURE=signature, HTTP_X_EVENT_TYPE=payload.get("event", ""))

    @override_settings(PESAWAY_WEBHOOK_SECRET="whsec")
    def test_signed_webhook_settles_once_and_bad_signature_is_rejected(self):
        with patch("ledger.services.requests.request", return_value=envelope({"inbound_payment_id": "IN-W", "status": "INITIATED"})):
            pr = PaymentService(sandbox=False, base_url=CORE).initiate_stk_push(self.account, amount_minor=20000, phone_number="254711000111")
        payload = {"event": "inbound_payment.settled", "inbound_payment_id": "IN-W", "status": "SETTLED", "amount": "200.00",
                   "currency": "KES", "external_reference": pr.originator_ref, "metadata": {}}
        self.assertEqual(self.signed_post(payload, signature="0" * 64).status_code, 401)
        self.assertEqual(self.signed_post(payload, secret="wrong").status_code, 401)
        pr.refresh_from_db()
        self.assertEqual(pr.status, PaymentRequest.Status.PROCESSING)
        for _ in range(2):  # gateway retries deliveries: the second one is a no-op
            response = self.signed_post(payload)
            self.assertEqual(response.status_code, 200)
        self.account.refresh_from_db()
        self.assertEqual(self.account.available_balance_minor, 20000)

    @override_settings(PESAWAY_WEBHOOK_SECRET="", ENV="production")
    def test_webhook_refused_outside_development_without_a_secret(self):
        self.assertEqual(self.signed_post({"event": "inbound_payment.settled"}, signature="x").status_code, 503)


@override_settings(NOTIFY_URL="https://stage-notify.tanzira.co.ke/api/core/send-notification/", NOTIFY_API_KEY="notify-key",
                   NOTIFY_SMS_TEMPLATE="sms_default", NOTIFY_EMAIL_TEMPLATE="email_default", NOTIFY_WEBHOOK_TOKEN="hook-token")
class NotificationBusContractTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(phone_number="254700900222", full_name="Notify User", email="n@example.com",
                                             account_type=User.AccountType.INDIVIDUAL, password="test-pass")

    def sms_event(self):
        return NotificationEvent.objects.create(user=self.user, channel="SMS", event_type="PAYMENT_SUCCESS", scheduled_for=timezone.now(),
                                                unique_identifier="uid-1", recipients=["0711000222"], context={"message": "Hi"})

    def test_send_request_shape_and_response_parsing(self):
        ok = FakeResponse(200, {"code": "100.000.000", "message": "Notification queued successfully", "notification_id": "N-1"})
        with patch("notifications.services.requests.post", return_value=ok) as post:
            result = NotificationInterface().send_sms("Hello", ["+254 711 000 222"], unique_identifier="uid-x")
        self.assertEqual(post.call_args.args[0], "https://stage-notify.tanzira.co.ke/api/core/send-notification/")
        self.assertEqual(post.call_args.kwargs["headers"]["X-API-KEY"], "notify-key")
        body = post.call_args.kwargs["json"]
        self.assertEqual(body["notification_type"], "sms")
        self.assertEqual(body["template"], "sms_default")
        self.assertEqual(body["recipients"], ["254711000222"])
        self.assertEqual(body["context"], {"message": "Hello"})
        self.assertEqual(body["unique_identifier"], "uid-x")
        self.assertEqual(result["notification_id"], "N-1")

    def test_503_saved_but_queue_unavailable_is_not_resent(self):
        event = self.sms_event()
        saved = FakeResponse(503, {"code": "999.999.999", "message": "Notification saved but queue unavailable"})
        with patch("notifications.services.requests.post", return_value=saved) as post:
            process_notification_event(event)
            process_notification_event(event)  # a second run must not resend
        post.assert_called_once()
        event.refresh_from_db()
        self.assertEqual(event.status, NotificationEvent.Status.SENT)
        self.assertTrue(event.provider_response["saved"])
        self.assertFalse(NotificationEvent.objects.filter(channel="EMAIL").exists())  # no backup email either

    def test_auth_and_rate_limit_errors_fail_with_the_bus_message(self):
        event = self.sms_event()
        with patch("notifications.services.requests.post", return_value=FakeResponse(403, {"error": "Invalid API key"})):
            process_notification_event(event)
        event.refresh_from_db()
        self.assertEqual(event.status, NotificationEvent.Status.FAILED)
        self.assertIn("Invalid API key", event.last_error)
        limited = FakeResponse(429, {"message": "Too many requests"}, headers={"Retry-After": "12"})
        with patch("notifications.services.requests.post", return_value=limited):
            with self.assertRaisesMessage(Exception, "retry after 12s"):
                NotificationInterface().send_sms("Hi", ["254711000222"])

    def test_delivery_webhook_requires_token_and_only_records_status(self):
        event = self.sms_event()
        event.status = NotificationEvent.Status.SENT
        event.provider_response = {"notification_id": "N-9"}
        event.save()
        body = {"notification_id": "N-9", "unique_identifier": "uid-1", "status": "Failed", "sent_time": "2026-12-28T10:00:00Z", "message": "DLR"}
        url = "/api/v1/notifications/webhook/"
        self.assertEqual(self.client.post(url, body, content_type="application/json").status_code, 401)
        self.assertEqual(self.client.post(url + "?token=nope", body, content_type="application/json").status_code, 401)
        for _ in range(2):
            response = self.client.post(url + "?token=hook-token", body, content_type="application/json")
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.json()["recorded"])
        event.refresh_from_db()
        self.assertEqual(event.status, NotificationEvent.Status.SENT)  # status info only: no resend, no state change
        self.assertEqual(event.provider_response["delivery"]["status"], "Failed")
        self.assertEqual(event.provider_response["notification_id"], "N-9")
