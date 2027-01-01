from unittest.mock import patch

from django.core.mail import EmailMessage
from django.test import SimpleTestCase, override_settings

from .services import NotificationDispatchError


@override_settings(EMAIL_BACKEND="notifications.email.NotifyBackend",
                   NOTIFY_URL="https://notify.test/api/core/send-notification/", NOTIFY_API_KEY="test")
class NotifyMailTests(SimpleTestCase):
    @patch("notifications.services.requests.post")
    def test_report(self, post):
        post.return_value.status_code = 200
        post.return_value.text = '{"notification_id":"n1"}'
        message = EmailMessage("Report", "Attached", to=["owner@example.com"])
        message.attach("report.pdf", b"pdf", "application/pdf")
        self.assertEqual(message.send(), 1)
        self.assertEqual(post.call_args.kwargs["json"]["context"]["attachments"][0]["contentBytes"], "cGRm")
        self.assertEqual(post.call_args.kwargs["headers"]["X-API-KEY"], "test")

    @override_settings(NOTIFY_API_KEY="")
    @patch("notifications.services.requests.post")
    def test_missing_key(self, post):
        with self.assertRaises(NotificationDispatchError):
            EmailMessage("Report", "Attached", to=["owner@example.com"]).send()
        post.assert_not_called()

    @patch("notifications.services.requests.post")
    def test_rendered_mail_bypasses_bus_template(self, post):
        from django.core.mail import EmailMultiAlternatives
        post.return_value.status_code = 200
        post.return_value.text = '{"notification_id":"n1"}'
        msg = EmailMultiAlternatives("Statement", "Total", to=["owner@example.org"], reply_to=["team@example.org"])
        msg.attach_alternative("<p>Total</p>", "text/html")
        msg.send()
        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["template"], "")
        self.assertEqual(payload["context"]["origin_email"], {"html": "<p>Total</p>", "message": "Total", "subject": "Statement"})
        self.assertEqual(payload["context"]["reply_to"], ["team@example.org"])

    def test_sign_in_uses_centered_official_logo_and_code(self):
        from types import SimpleNamespace
        from .services import build_email_message
        event = SimpleNamespace(user_id=None, event_type="LOGIN_OTP", context={"otp": "00231"},
                                template=SimpleNamespace(subject_template=""))
        _, text, html = build_email_message(event)
        self.assertIn("00231", text)
        self.assertIn(">00231</strong>", html)
        self.assertIn('/static/notifications/quickbills-logo-email.png"', html)
        self.assertNotIn("reports/quickbills-logo.png", html)
        self.assertNotIn("data:image", html)
